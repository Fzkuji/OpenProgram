"""A Codex turn over the ChatGPT backend's WebSocket, sent as a delta.

The ChatGPT backend takes a streamed Responses turn over a WebSocket as
well as over HTTP, the way Codex's own client sends it (codex-rs
``WebsocketSession``): the handshake carries the turn's headers with
``OpenAI-Beta: responses_websockets=2026-02-06``, the message is the HTTP
body with ``"type": "response.create"`` ahead of it, and every event comes
back as one text frame, the same JSON the HTTP stream carries.

Two things make it worth having:

* **Delta turns.** A conversation's socket is kept between its turns. A turn
  that carries on from the last one (every field but ``input`` as the last
  turn sent it, and its input starting with the last turn's input and then
  that turn's output items) goes as only its new input after
  ``previous_response_id``. With ``store: false`` the backend holds a
  response only for the socket it was made on, so the id is only ever named
  on that socket. Anything else goes whole on the kept socket.
* **Long turns.** On some networks a streamed HTTP reply from chatgpt.com is
  cut at about 120 s; the same turn over the WebSocket runs to its end.

Anything the socket cannot do falls back to HTTP, before any of the reply
is handed on (:class:`SocketUnavailable`): a refused handshake (that host
is then spoken HTTP for :data:`SHUN_S`), a connection limit, a socket that
the backend closes or that will not take the message, and a message as big as
one the host closed 1009 (message too big) on.

The sockets live on the process's provider loop (``http_transport/sockets.py``)
and are read there all the time, so a socket the backend closed between two
turns, or one the computer slept or changed networks on, is known to be gone
before a turn is written, and the turn goes whole on a new socket. It does so
too when the backend answers that it did not take the turn
(``previous_response_not_found``, a close). A socket, kept or new, that breaks
without such an answer once the turn is written may have delivered it: that is
a lost connection for the retry policy, never a second silent send.

Each turn tells where its time went (``safe_http.tell_network``), as
magpie's ``socketTrace`` tells its client trace: on a new socket the dial's
name resolution, connect and TLS, and the handshake's round trip as the wait
for the connection (``pool``: the socket is the connection, got once the
handshake is answered); on a kept one none of these (``reused``); then the
message's ``send`` and the ``wait`` to the first frame, the reply's first byte.
The name is resolved here, with the loop's own resolver, and the socket opens
to the addresses it found, one after another as asyncio tries them, so the
dial makes no second lookup; through a proxy the proxy resolves it.

The design follows magpie's ``codex_socket*.go`` (yetone/magpie, MIT).
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import ipaddress
import json
import logging
import os
import socket
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from openprogram.models.providers.adapters.openai_codex.read_budget import StreamTotalTimeout
from openprogram.models.providers.failures.errors import StreamAborted
from openprogram.models.providers.http_transport.accounts import account_of
from openprogram.models.providers.http_transport.provider_loop import provider_loop
from openprogram.models.providers.http_transport.sockets import SocketPool, compression, open_socket, tls_options
from openprogram.models.providers.shared.wire_history import item_values
from openprogram.models.providers.streams.stream_retry import ProviderStreamError

_log = logging.getLogger(__name__)

BETA = "responses_websockets=2026-02-06"
# The handshake's bound, as Codex's own websocket_connect_timeout.
DIAL_TIMEOUT_S = 30.0
# How long a kept socket waits for its conversation's next turn.
KEEP_IDLE_S = 10 * 60.0
# How long a socket is used from its handshake (the backend ends one at 60 minutes).
KEEP_AGE_S = 55 * 60.0
# Sockets kept at most; the least recently used goes first.
KEEP_MAX = 32
# How long a host that refused the socket is spoken HTTP before it is tried again.
SHUN_S = 10 * 60.0
# Frames read ahead of the reply proper, to tell an error before anything is handed on.
PRELUDE_FRAMES = 8
# Frames that are the transport's own and never part of the reply.
# ``codex.rate_limits`` carries the plan windows; it goes to the turn's
# ``on_frame`` (quota capture) and not into the reply.
_TRANSPORT_FRAMES = frozenset({
    "codex.rate_limits",
    "codex.response.metadata",
    "responsesapi.websocket_timing",
})
_TERMINAL = frozenset({"response.completed", "response.incomplete", "response.failed", "response.done"})
# Item fields the backend writes that a client does not send back.
_NOT_COMPARED = frozenset({"id", "status", "phase"})
# Handshake headers that belong to the HTTP request only.
_HTTP_ONLY_HEADERS = frozenset({
    "content-type", "content-length", "content-encoding", "accept",
    "accept-encoding", "host", "openai-beta",
})


class SocketUnavailable(Exception):
    """The turn goes over HTTP: nothing of it has reached the caller."""


class NewSocketBroke(ProviderStreamError):
    """A new socket took the turn and broke, or stayed silent, before the reply.

    The backend may have the turn, so another send is the retry policy's
    decision. That one goes over HTTP: on some networks a socket opens and
    then carries nothing.
    """


class _Again(Exception):
    """A kept socket did not take the turn: try a new socket."""


def enabled() -> bool:
    return os.environ.get("OPENPROGRAM_CODEX_WEBSOCKET", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def socket_url(base_url: str) -> str:
    """The WebSocket URL of a Codex base URL's turn endpoint."""
    url = f"{base_url.rstrip('/')}/codex/responses"
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):]
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):]
    return url


# ---------------------------------------------------------------------------
# Host memory: refused handshakes and message-size caps
# ---------------------------------------------------------------------------

_shunned: dict[str, float] = {}
_too_big: dict[str, tuple[int, float]] = {}


def _is_shunned(host: str) -> bool:
    until = _shunned.get(host)
    if until is None:
        return False
    if time.monotonic() >= until:
        _shunned.pop(host, None)
        return False
    return True


def _shun(host: str, why: str) -> None:
    if host not in _shunned:
        _log.info("codex: %s refused the WebSocket (%s); its turns go over HTTP for %ds", host, why, SHUN_S)
    _shunned[host] = time.monotonic() + SHUN_S


def _message_too_big(host: str, size: int) -> bool:
    entry = _too_big.get(host)
    if entry is None:
        return False
    if time.monotonic() >= entry[1]:
        _too_big.pop(host, None)
        return False
    return size >= entry[0]


def _refused_too_big(host: str, size: int) -> None:
    previous = _too_big.get(host)
    smallest = size if previous is None else min(size, previous[0])
    if previous is None:
        _log.info("codex: %s closed the WebSocket on a %d-byte turn as too big; turns that big go over HTTP", host, size)
    _too_big[host] = (smallest, time.monotonic() + SHUN_S)


# ---------------------------------------------------------------------------
# Turn shape: what of a turn the next one is compared with
# ---------------------------------------------------------------------------

def _same_json(text: str) -> Any:
    """A tool call's ``arguments`` as the JSON it says, however it is spaced."""
    try:
        return {"json": json.loads(text)}
    except (TypeError, ValueError):
        return text


def _bare(value: Any) -> Any:
    """``value`` without nulls, empty lists, annotations or logprobs at any depth.

    A tool call's ``arguments`` compare as the JSON they hold: the backend
    writes them compact, a client re-serializes them with its own spacing.
    """
    if isinstance(value, dict):
        return {
            key: _same_json(item) if key == "arguments" and isinstance(item, str) else _bare(item)
            for key, item in value.items()
            if key not in ("annotations", "logprobs")
            and item is not None
            and not (isinstance(item, list) and not item)
        }
    if isinstance(value, list):
        return [_bare(item) for item in value]
    return value


def item_digest(item: Any) -> str | None:
    """An input or output item's digest as the backend and the client both have it.

    The item's own ``id`` and ``status`` are left out (a client sends items
    back without the ids the backend gave), and so is anything empty, and a
    message's ``phase``, which the backend writes and a client need not keep:
    the continued turn reads the backend's own copy of the item.
    """
    if not isinstance(item, dict):
        return None
    bare = _bare({key: value for key, value in item.items() if key not in _NOT_COMPARED})
    raw = json.dumps(bare, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TurnShape:
    fields: dict[str, str]
    input: list[Any]
    digests: list[str]

    @classmethod
    def of(cls, body: dict[str, Any]) -> "TurnShape | None":
        """The body's shape; ``None`` for one that cannot be continued from."""
        if "previous_response_id" in body or not isinstance(body.get("input"), list):
            return None
        digests = item_values(body["input"], item_digest)
        if any(digest is None for digest in digests):
            return None
        fields = {
            key: json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            for key, value in body.items()
            if key not in ("input", "client_metadata", "stream_options")
        }
        return cls(fields=fields, input=list(body["input"]), digests=digests)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Kept sockets
# ---------------------------------------------------------------------------

@dataclass
class _Dialed:
    """Where a new socket's dial went, for its first turn's timing (ms)."""

    began: float
    started: float
    dns: float | None = None
    connect: float | None = None
    tls: float | None = None
    pool: float | None = None
    proxied: bool = False


@dataclass
class _Kept:
    connection: Any
    key: str
    host: str
    opened: float
    account: frozenset[str] = frozenset()
    used: float = 0.0
    fields: dict[str, str] | None = None
    input: list[str] = field(default_factory=list)
    output: list[str] = field(default_factory=list)
    reply_id: str = ""
    dialed: _Dialed | None = None

    def delta(self, body: dict[str, Any], shape: TurnShape) -> dict[str, Any] | None:
        """``body`` as its new input after ``previous_response_id``, when it carries on."""
        if not self.reply_id or self.fields is None or shape.fields != self.fields:
            return None
        carried = self.input + self.output
        if len(shape.digests) <= len(carried) or shape.digests[: len(carried)] != carried:
            return None
        return {
            "previous_response_id": self.reply_id,
            **{key: value for key, value in body.items() if key != "input"},
            "input": shape.input[len(carried):],
        }

    async def close(self) -> None:
        await self.connection.close()

    def close_soon(self) -> None:
        """Close it without waiting for the backend's answer."""
        self.connection.close_soon()


def _codex_sockets(owner: Any) -> SocketPool:
    return SocketPool(owner, idle_s=KEEP_IDLE_S, age_s=KEEP_AGE_S, maximum=KEEP_MAX)


def _pool() -> SocketPool:
    return provider_loop().part(_codex_sockets)


def keep_key(url: str, headers: dict[str, str], body: dict[str, Any], proxy: str | None = None) -> str:
    """The conversation's key among kept sockets; ``""`` for a turn that names none.

    It covers the sign-in, so another account's turn never finds the socket,
    and the proxy, so a changed one is used from the next turn on.
    """
    conversation = body.get("prompt_cache_key") or ""
    if not conversation:
        return ""
    lowered = {name.lower(): value for name, value in headers.items()}
    parts = [url, lowered.get("authorization", ""), lowered.get("chatgpt-account-id", ""), proxy or "",
             str(conversation)]
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


async def drain() -> None:
    """Close every kept socket."""
    await provider_loop().call(_pool().close)


# ---------------------------------------------------------------------------
# One turn
# ---------------------------------------------------------------------------

def _close_code(exc: BaseException) -> int | None:
    received = getattr(exc, "rcvd", None)
    return getattr(received, "code", None)


def _error_status(frame: dict[str, Any]) -> int:
    for key in ("status", "status_code"):
        value = frame.get(key)
        if isinstance(value, int):
            return value
    return 0


class SocketTurn:
    """A turn whose reply has begun on a socket: its events, as the HTTP stream's."""

    def __init__(self, kept: _Kept, shape: TurnShape | None, prelude: list[dict[str, Any]], size: int,
                 on_frame: Any = None) -> None:
        self._kept = kept
        self._on_frame = on_frame
        self._shape = shape
        self._prelude = prelude
        self._size = size
        self._output: list[str] = []
        self._finished = False

    def _note(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "response.output_item.done" and self._shape is not None:
            digest = item_digest(frame.get("item"))
            if digest is None:
                self._shape = None
            else:
                self._output.append(digest)
        elif kind == "response.completed":
            self._finished = True
            reply_id = (frame.get("response") or {}).get("id") or ""
            if reply_id and self._shape is not None:
                self._kept.fields = self._shape.fields
                self._kept.input = self._shape.digests
                self._kept.output = self._output
                self._kept.reply_id = reply_id
                _pool().put(self._kept)
            else:
                self._kept.close_soon()
        elif kind in _TERMINAL or kind == "error":
            self._finished = True
            self._kept.close_soon()

    async def events(self, receive_next) -> AsyncIterator[dict[str, Any]]:
        """The reply's events; ``receive_next`` reads one frame under the caller's budgets.

        A socket left before its turn's end is closed, never kept.
        """
        try:
            for frame in self._prelude:
                self._note(frame)
                yield frame
            while not self._finished:
                try:
                    raw = await receive_next(self._kept.connection)
                except Exception as exc:
                    if type(exc).__name__.startswith("Connection"):
                        raise ProviderStreamError(
                            "Codex WebSocket ended before a terminal response event",
                            retryable=True,
                        ) from exc
                    raise
                frame = _parse(raw)
                if frame is None or frame.get("type") in _TRANSPORT_FRAMES:
                    _hand_on(frame, self._on_frame)
                    continue
                self._note(frame)
                yield frame
        finally:
            if not self._finished:
                self._finished = True
                self._kept.close_soon()


def _hand_on(frame: dict[str, Any] | None, on_frame: Any) -> None:
    """Give a transport frame to the turn's observer; it never fails the turn."""
    if frame is None or on_frame is None:
        return
    try:
        on_frame(frame)
    except Exception:
        _log.debug("codex: transport frame observer failed", exc_info=True)


def _parse(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    try:
        frame = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return frame if isinstance(frame, dict) else None


_connection_class: Any = None


def _connection() -> Any:
    """The client connection that ends its TCP connection once its close is answered.

    A plain websockets client that closes waits, after the backend has
    answered its close frame, for the backend to drop the TCP connection
    (up to ``close_timeout``); through chatgpt.com that takes about two
    seconds, and a turn's loop closing its kept socket waited for it. Once
    both close frames have crossed, the WebSocket is closed and nothing more
    can arrive on it, so this end drops the connection itself (RFC 6455
    7.1.1 lets a client do so). A close the backend started is answered and
    left to the backend to end, as before.

    A tunnel lost before the connection was made is left to
    ``host.security.websocket_proxy``, whose class this one extends.
    """
    global _connection_class
    if _connection_class is None:
        from openprogram.host.security.websocket_proxy import client_connection

        class _Connection(client_connection()):
            # Made once the TCP connection is (asyncio makes the protocol
            # before TLS begins); ``connection_made`` comes once TLS is done.
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.born_at = time.monotonic()
                self.made_at: float | None = None
                marks = _dialing.get()
                if marks is not None:
                    marks.append(self)

            def connection_made(self, transport: Any) -> None:
                self.made_at = time.monotonic()
                super().connection_made(transport)

            def data_received(self, data: bytes) -> None:
                super().data_received(data)
                protocol = self.protocol
                if (
                    protocol.close_sent is not None
                    and protocol.close_rcvd is not None
                    and protocol.close_rcvd_then_sent is False
                    and not self.transport.is_closing()
                ):
                    self.transport.abort()

        _connection_class = _Connection
    return _connection_class


#: The connections a dial made, in its task: one is made once its TCP
#: connection is, so a dial that failed with none went no further than that.
_dialing: contextvars.ContextVar[list | None] = contextvars.ContextVar("codex_socket_dialing", default=None)


def _ms(start: float | None, end: float | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start) * 1000, 1)


async def _connect(url: str, options: dict[str, Any], dialed: _Dialed) -> Any:
    """The socket at ``url``: through the proxy ``options`` names, or straight
    to the addresses its name resolves to, the resolution timed on ``dialed``."""
    from websockets.asyncio.client import connect

    if options.get("proxy"):
        dialed.proxied = True
        return await connect(url, **options)
    parts = urlsplit(url)
    name = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    loop = asyncio.get_running_loop()
    try:
        ipaddress.ip_address(name)
        literal = True
    except ValueError:
        literal = False
    infos = await loop.getaddrinfo(name, port, type=socket.SOCK_STREAM)
    resolved = time.monotonic()
    if not literal:
        dialed.dns = _ms(dialed.began, resolved)
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        raise OSError(f"{name} resolves to no address")
    last: OSError | None = None
    for address in addresses:
        left = dialed.began + DIAL_TIMEOUT_S - time.monotonic()
        if left <= 0:
            break
        marks: list = []
        token = _dialing.set(marks)
        try:
            # the Host header and TLS name stay the URL's own
            return await connect(url, **{**options, "open_timeout": left}, host=address, port=port)
        except OSError as exc:
            if marks:
                raise  # connected, then failed: no other address is tried
            last = exc
        finally:
            _dialing.reset(token)
    raise last or TimeoutError("the socket's dial timed out")


async def _dial(url: str, headers: dict[str, str], key: str, host: str, proxy: str | None = None) -> _Kept:
    from websockets.exceptions import InvalidStatus

    from openprogram.host.security.http_proxy import proxy_for_url

    handshake = {
        name: value for name, value in headers.items()
        if name.lower() not in _HTTP_ONLY_HEADERS
    }
    handshake["OpenAI-Beta"] = BETA
    options = {
        "additional_headers": handshake,
        "proxy": proxy or proxy_for_url(url),
        "open_timeout": DIAL_TIMEOUT_S,
        "max_size": None,
        # The backend pings, and the system probes the TCP connection.
        "ping_interval": None,
        "user_agent_header": None,
        "create_connection": _connection(),
        **compression(),
        **await tls_options(url),
    }
    dialed = _Dialed(began=time.monotonic(), started=time.time())
    try:
        connection = await open_socket(lambda: _connect(url, options, dialed), proxied=bool(options["proxy"]))
    except InvalidStatus as exc:
        status = exc.response.status_code
        # An account's or a passing fault is told by HTTP as it is.
        if status not in (401, 429) and status < 500:
            _shun(host, f"HTTP {status}")
        raise SocketUnavailable(f"handshake answered {status}") from exc
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _shun(host, type(exc).__name__)
        raise SocketUnavailable(str(exc)) from exc
    now = time.monotonic()
    born, made = connection.dialled.born_at, connection.dialled.made_at
    # what came before the TCP connection: after the resolution, or the
    # whole dial to the proxy and its tunnel
    dialed.connect = _ms(dialed.began + (dialed.dns or 0) / 1000, born)
    if url.startswith("wss://"):
        dialed.tls = _ms(born, made)
    dialed.pool = _ms(made or born, now)
    return _Kept(connection=connection, key=key, host=host, opened=now, used=now, dialed=dialed,
                 account=account_of(headers.items()))


def _tell_turn(dialed: _Dialed | None, began: float, started: float, sending: float, wrote: float,
               heard: float) -> None:
    """Tell the try's trace where the turn's time went up to its first frame
    (magpie ``socketTrace``): a new socket's dial and handshake, or none on a
    kept one; the message's write; the wait for the first frame."""
    from openprogram.host.security.safe_http import NetTiming, tell_network

    timing = NetTiming(consumer="provider.openai_codex.websocket", started=started, reused=dialed is None,
                       send=_ms(sending, wrote), wait=_ms(wrote, heard), head=_ms(began, heard))
    if dialed is not None:
        timing.dns, timing.connect, timing.tls, timing.pool = dialed.dns, dialed.connect, dialed.tls, dialed.pool
        timing.proxied = dialed.proxied
    tell_network(timing)


async def _begin(
    kept: _Kept,
    message: str,
    shape: TurnShape | None,
    *,
    reused: bool,
    receive_next,
    on_frame: Any = None,
) -> SocketTurn:
    """Send the message and read the frames ahead of the reply proper."""
    def unavailable(exc: BaseException | None, why: str) -> Exception:
        if exc is not None and _close_code(exc) == 1009:
            _refused_too_big(kept.host, len(message))
        return _Again(why) if reused else SocketUnavailable(why)

    # a new socket's first turn began with its dial; a kept one's, now
    dialed, kept.dialed = kept.dialed, None
    began = dialed.began if dialed is not None else time.monotonic()
    started = dialed.started if dialed is not None else time.time()
    sending = time.monotonic()
    try:
        await kept.connection.send(message)
    except asyncio.CancelledError:
        kept.close_soon()
        raise
    except Exception as exc:
        kept.close_soon()
        raise unavailable(exc, "the socket would not take the turn") from exc
    wrote = time.monotonic()

    prelude: list[dict[str, Any]] = []
    for index in range(PRELUDE_FRAMES):
        try:
            raw = await receive_next(kept.connection)
            if index == 0:
                _tell_turn(dialed, began, started, sending, wrote, time.monotonic())
        except asyncio.CancelledError:
            kept.close_soon()
            raise
        except (ProviderStreamError, StreamAborted, StreamTotalTimeout):
            kept.close_soon()
            raise
        except Exception as exc:
            kept.close_soon()
            if _close_code(exc) is None:
                broke = ProviderStreamError if reused else NewSocketBroke
                raise broke(
                    f"Codex WebSocket broke before the reply began ({type(exc).__name__})", retryable=True,
                ) from exc
            raise unavailable(exc, "the socket ended before the reply") from exc
        frame = _parse(raw)
        if frame is None or frame.get("type") in _TRANSPORT_FRAMES:
            _hand_on(frame, on_frame)
            continue
        if frame.get("type") == "error":
            kept.close_soon()
            error = frame.get("error") if isinstance(frame.get("error"), dict) else {}
            if reused:
                # previous_response_not_found, the connection limit, any fault:
                # a new socket answers for itself.
                raise _Again(str(error.get("code") or "error frame"))
            if error.get("code") == "websocket_connection_limit_reached":
                raise SocketUnavailable("connection limit reached")
            status = _error_status(frame)
            text = json.dumps(error or frame, ensure_ascii=False)
            if 400 <= status <= 599:
                # The credential layer retries or switches on a status
                # (models/providers/streaming/credential_failover.py); the transport does not.
                raise ProviderStreamError(
                    f"HTTP {status}: {text}",
                    http_status=status,
                    error_text=text,
                    retryable=False,
                )
        prelude.append(frame)
        break
    return SocketTurn(kept, shape, prelude, len(message), on_frame)


def _message(body: dict[str, Any]) -> str:
    return json.dumps({"type": "response.create", **body}, ensure_ascii=False)


async def open_turn(
    *,
    base_url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    receive_next,
    on_frame: Any = None,
) -> SocketTurn:
    """Begin a streamed turn on a socket; :class:`SocketUnavailable` means use HTTP.

    ``receive_next(connection)`` reads one frame, applying the caller's idle,
    stall and cancel budgets. ``on_frame(frame)`` is given each transport
    frame (``codex.rate_limits`` and the like) that is not part of the reply.
    """
    url = socket_url(base_url)
    host = urlsplit(url).netloc
    if not enabled() or not body.get("stream") or _is_shunned(host):
        raise SocketUnavailable("WebSocket not in use for this turn")

    from openprogram.host.security.http_proxy import proxy_for_url

    proxy = proxy_for_url(url)
    key = keep_key(url, headers, body, proxy)
    shape = TurnShape.of(body) if key else None
    if shape is None:
        key = ""
    # Written only for a turn that goes whole: it holds the conversation.
    whole: str | None = None

    kept = _pool().take(key)
    if kept is not None:
        delta = kept.delta(body, shape) if shape is not None else None
        message = _message(body if delta is None else delta)
        if delta is None:
            whole = message
        _log.debug(
            "codex: turn on the kept socket %s (%d bytes)",
            f"as a delta of {len(delta['input'])} item(s)" if delta is not None else "whole",
            len(message),
        )
        if _message_too_big(host, len(message)):
            kept.close_soon()
        else:
            try:
                return await _begin(kept, message, shape, reused=True, receive_next=receive_next,
                                    on_frame=on_frame)
            except _Again as exc:
                _log.debug("codex: kept socket failed before the reply (%s); opening a new one", exc)

    if whole is None:
        whole = _message(body)
    if _message_too_big(host, len(whole)):
        raise SocketUnavailable("turn as big as one the host refused")
    fresh = await _dial(url, headers, key, host, proxy)
    return await _begin(fresh, whole, shape, reused=False, receive_next=receive_next, on_frame=on_frame)
