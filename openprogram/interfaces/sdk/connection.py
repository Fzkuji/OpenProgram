"""One authenticated connection to a Worker: its WebSocket and its HTTP routes.

The Worker is found the way the CLI finds it (``resolve_backend_endpoint``:
the profile's access snapshot, a nonce/HMAC challenge, then the owner
token), or named by URL and credential (another computer's Worker, with the
device credential its pairing gave). The socket is the one the Web UI and
the TUI hold: every frame the Worker broadcasts arrives on it, so each
listener says which frames it wants.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Sequence

from openprogram.interfaces.sdk.errors import (
    AuthenticationError,
    ConnectionLost,
    RequestError,
    WorkerNotFound,
)

_log = logging.getLogger(__name__)

#: The name the SDK gives itself in a ``chat`` command (``handshake.client_identity``).
CLIENT_NAME = "openprogram-sdk"

_CONNECT_TIMEOUT_S = 10.0
_REQUEST_TIMEOUT_S = 30.0
_START_TIMEOUT_S = 60.0
_START_POLL_S = 0.5
# The last frame the Worker sends a new socket before it reads commands.
_READY_FRAME = "worker_capabilities"
#: The largest server-sent event :meth:`Connection.stream` takes, in bytes.
DEFAULT_MAX_FRAME_BYTES = 1_048_576


@dataclass(frozen=True)
class Endpoint:
    """Where a Worker listens and the credential it takes."""

    origin: str
    token: str = field(repr=False)

    @property
    def websocket_url(self) -> str:
        parsed = urllib.parse.urlsplit(self.origin)
        return f"{'wss' if parsed.scheme == 'https' else 'ws'}://{parsed.netloc}/ws"


def resolve_endpoint(url: str | None = None, token: str | None = None, *,
                     start: bool = True, timeout: float = _START_TIMEOUT_S) -> Endpoint:
    """The Worker to talk to.

    With ``url`` and ``token``, that Worker. Otherwise this profile's
    (``OPENPROGRAM_PROFILE``, as ``--profile`` sets it), challenge-verified
    before its token is read; with ``start``, a Worker is started when none
    is up and waited for up to ``timeout`` seconds.
    """
    from openprogram.host.security.backend_endpoint import OwnerAuthError, canonicalize_origin

    if url is not None or token is not None:
        if not url or not token:
            raise WorkerNotFound("a Worker named by URL also needs its token")
        try:
            return Endpoint(origin=canonicalize_origin(url.rstrip("/")), token=token)
        except OwnerAuthError as exc:
            raise WorkerNotFound(f"not a Worker address: {url} ({exc})") from exc
    endpoint = _local_endpoint()
    if endpoint is not None or not start:
        if endpoint is None:
            raise WorkerNotFound("no OpenProgram Worker is running for this profile; "
                                 "start one with `openprogram worker start`")
        return endpoint
    from openprogram.operations.worker import spawn_detached

    spawn_detached()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        endpoint = _local_endpoint()
        if endpoint is not None:
            return endpoint
        time.sleep(_START_POLL_S)
    raise WorkerNotFound(f"the OpenProgram Worker did not start within {timeout:.0f} s; "
                         "`openprogram logs` says why")


def _local_endpoint() -> Endpoint | None:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    try:
        found = resolve_backend_endpoint()
    except (OwnerAuthError, OSError, ValueError):
        return None
    return Endpoint(origin=found.origin, token=found.token)


@dataclass(frozen=True)
class Transmission:
    """Exactly what was sent, pinned to the transport that accepted the write."""

    socket: Any = field(repr=False)
    payload: str = field(repr=False)


class _Listener:
    """Frames one waiter wants, queued in arrival order."""

    def __init__(self, wants: Callable[[dict], bool], *, bound: bool = False) -> None:
        self.bound = bound
        self.wants = wants
        self.queue: asyncio.Queue = asyncio.Queue()


class Connection:
    """The socket, its reader and the HTTP requests, on one event loop."""

    def __init__(self, endpoint: Endpoint, *,
                 auto_reconnect: bool = False,
                 max_reconnect_attempts: int = 5,
                 reconnect_base_delay_s: float = 0.25,
                 sleep_fn: Callable[[float], Awaitable[Any]] | None = None) -> None:
        self.endpoint = endpoint
        self.server: dict = {}
        self.capabilities: frozenset[str] = frozenset()
        self._auto_reconnect = bool(auto_reconnect)
        self._max_reconnect_attempts = max(1, int(max_reconnect_attempts))
        self._reconnect_base_delay_s = max(0.0, float(reconnect_base_delay_s))
        self._sleep_fn = sleep_fn
        self._ws = None
        self._reader: asyncio.Task | None = None
        self._listeners: list[_Listener] = []
        self._closed: ConnectionLost | None = None
        self._closing = False
        self._connected_event: asyncio.Event | None = None
        self._last_seq: int = 0

    @property
    def last_seq(self) -> int:
        """Latest broadcast sequence cursor observed on this connection."""
        return self._last_seq

    def _track_seq(self, frame: dict) -> None:
        raw_seq = frame.get("seq")
        if raw_seq is None:
            raw_seq = frame.get("replay_seq")
        if isinstance(raw_seq, int) and raw_seq > self._last_seq:
            self._last_seq = raw_seq
        elif frame.get("type") == "frames_replayed":
            data = frame.get("data")
            if isinstance(data, dict) and isinstance(data.get("latest_seq"), int):
                if data.get("truncated") or data["latest_seq"] > self._last_seq:
                    self._last_seq = data["latest_seq"]

    # -- the socket ----------------------------------------------------------

    async def _open_ws(self) -> Any:
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus, WebSocketException

        try:
            return await connect(
                self.endpoint.websocket_url,
                additional_headers={"Authorization": f"Bearer {self.endpoint.token}",
                                    "Origin": self.endpoint.origin},
                open_timeout=_CONNECT_TIMEOUT_S, max_size=None,
            )
        except InvalidStatus as exc:
            status = exc.response.status_code
            if status in (401, 403):
                raise AuthenticationError(f"the Worker refused the credential (HTTP {status})",
                                          code="unauthorized") from exc
            raise WorkerNotFound(f"the Worker refused the connection (HTTP {status})") from exc
        except (OSError, TimeoutError, WebSocketException) as exc:
            raise WorkerNotFound(f"cannot reach the Worker at {self.endpoint.origin}: {exc}") from exc

    async def connect(self) -> None:
        self._ws = await self._open_ws()
        self._closed = None
        self._closing = False
        self._connected_event = asyncio.Event()
        ready = self.listen(lambda frame: frame.get("type") == _READY_FRAME)
        self._reader = asyncio.create_task(self._read(), name="openprogram-sdk-reader")
        try:
            frame = await self.next(ready, timeout=_CONNECT_TIMEOUT_S)
        except BaseException:
            self.unlisten(ready)
            await self.close()
            raise
        self.unlisten(ready)
        self._note_server(frame)
        self._connected_event.set()

    def _note_server(self, frame: dict) -> None:
        server = frame.get("server") if isinstance(frame.get("server"), dict) else {}
        names = {name for name, on in (frame.get("data") or {}).items() if on is True}
        names |= {name for name in server.get("capabilities") or () if isinstance(name, str)}
        self.server = server
        self.capabilities = frozenset(names)

    async def _await_ready_frame(self, ws: Any) -> dict | None:
        async for raw in ws:
            try:
                frame = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(frame, dict) and frame.get("type") == _READY_FRAME:
                return frame
        return None

    async def _reconnect(self) -> bool:
        if self._connected_event is not None:
            self._connected_event.clear()
        sleep = self._sleep_fn or asyncio.sleep
        for attempt in range(self._max_reconnect_attempts):
            if self._closing:
                return False
            delay = min(self._reconnect_base_delay_s * (2 ** attempt), 8.0)
            if delay > 0:
                await sleep(delay)
            if self._closing:
                return False
            ws = None
            try:
                ws = await self._open_ws()
                ready_frame = await asyncio.wait_for(
                    self._await_ready_frame(ws),
                    timeout=_CONNECT_TIMEOUT_S,
                )
                if ready_frame is None:
                    await ws.close()
                    continue
                self._ws = ws
                self._note_server(ready_frame)
                self._closed = None
                if self._last_seq > 0:
                    try:
                        await self._ws.send(json.dumps({
                            "action": "replay_frames",
                            "after_seq": self._last_seq,
                        }))
                    except Exception as replay_exc:
                        _log.debug("failed requesting replay_frames on reconnect: %s", replay_exc)
                if self._connected_event is not None:
                    self._connected_event.set()
                return True
            except AuthenticationError:
                if ws is not None:
                    await ws.close()
                return False
            except asyncio.CancelledError:
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception as close_exc:
                        _log.debug("failed closing websocket on reconnect cancel: %s", close_exc)
                raise
            except Exception:
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception as close_exc:
                        _log.debug("failed closing websocket after reconnect error: %s", close_exc)
                continue
        return False

    async def _read(self) -> None:
        from websockets.exceptions import ConnectionClosed

        reason = "the Worker closed the connection"
        try:
            while True:
                try:
                    async for raw in self._ws:
                        try:
                            frame = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        if not isinstance(frame, dict):
                            continue
                        self._track_seq(frame)
                        if frame.get("type") == _READY_FRAME:
                            self._note_server(frame)
                        for listener in list(self._listeners):
                            try:
                                wanted = listener.wants(frame)
                            except Exception:  # noqa: BLE001 - a malformed frame is no one's
                                wanted = False
                            if wanted:
                                listener.queue.put_nowait(frame)
                    if self._closing or not self._auto_reconnect:
                        break
                except ConnectionClosed as exc:
                    reason = f"the Worker closed the connection ({exc})"
                    if self._closing or not self._auto_reconnect:
                        break
                # A new connection may replay broadcasts. It cannot establish whether a
                # write reached the old Worker or restore a missing private acknowledgement.
                for listener in list(self._listeners):
                    if listener.bound:
                        listener.queue.put_nowait(ConnectionLost(reason))
                if not await self._reconnect():
                    break
        except asyncio.CancelledError:
            reason = "the client closed the connection"
            raise
        finally:
            self._closed = ConnectionLost(reason)
            if self._connected_event is not None:
                self._connected_event.set()
            for listener in list(self._listeners):
                listener.queue.put_nowait(self._closed)

    def listen(self, wants: Callable[[dict], bool], *, bound: bool = False) -> _Listener:
        """Start keeping the frames ``wants`` accepts, from now on."""
        listener = _Listener(wants, bound=bound)
        if self._closed is not None:
            listener.queue.put_nowait(self._closed)
        self._listeners.append(listener)
        return listener

    def unlisten(self, listener: _Listener) -> None:
        try:
            self._listeners.remove(listener)
        except ValueError:
            pass

    async def next(self, listener: _Listener, *, timeout: float | None = None) -> dict:
        """The listener's next frame; raises :class:`ConnectionLost` once the socket closed."""
        try:
            item = await asyncio.wait_for(listener.queue.get(), timeout)
        except asyncio.TimeoutError:
            raise RequestError("the Worker did not answer in time", code="timeout") from None
        if isinstance(item, ConnectionLost):
            listener.queue.put_nowait(item)
            raise ConnectionLost(str(item))
        return item

    async def send(self, command: dict) -> Transmission:
        """Wait for a usable socket before writing. A failed write has an unknown outcome."""
        if self._closed is not None:
            raise ConnectionLost(str(self._closed))
        if self._connected_event is not None and not self._connected_event.is_set() and self._auto_reconnect:
            try:
                await asyncio.wait_for(self._connected_event.wait(), timeout=max(_CONNECT_TIMEOUT_S, 15.0))
            except asyncio.TimeoutError:
                raise ConnectionLost("reconnect timed out") from None
        frame = Transmission(self._ws, json.dumps(command, ensure_ascii=False))
        await self.write(frame)
        return frame

    async def write(self, frame: Transmission) -> None:
        """A repeat the Worker asked for goes out on the original socket."""
        from websockets.exceptions import ConnectionClosed

        if self._closed is not None or self._closing or frame.socket is not self._ws or (
            self._connected_event is not None and not self._connected_event.is_set()
        ):
            raise ConnectionLost("the original Worker connection is no longer available")
        try:
            await frame.socket.send(frame.payload)
        except (ConnectionClosed, OSError) as exc:
            raise ConnectionLost(f"the Worker closed the connection ({exc})") from exc

    async def ask(self, command: dict, answers: Callable[[dict], bool], *,
                  timeout: float = _REQUEST_TIMEOUT_S) -> dict:
        """Send ``command`` and return the first frame ``answers`` accepts.

        A refusal of the action (``operation_error`` naming it,
        ``action_error``, or ``forbidden`` when the access does not cover it)
        raises :class:`RequestError`.
        """
        action = command.get("action")

        def forbidden(frame: dict) -> bool:
            # A frame of this type with ``data`` is a turn's stream error.
            return (frame.get("type") == "error" and frame.get("error") == "forbidden" and "data" not in frame
                    and frame.get("action") == action
                    and all(frame.get(name) in (None, command.get(name)) for name in ("request_id", "session_id")))

        def wanted(frame: dict) -> bool:
            if forbidden(frame):
                return True
            if frame.get("type") in ("action_error", "operation_error"):
                data = frame.get("data") or {}
                if command.get("command_id") and data.get("command_id") != command["command_id"]:
                    return False
                if data.get("session_id") and command.get("session_id") and data["session_id"] != command["session_id"]:
                    return False
                return data.get("action") == action or (
                    frame["type"] == "action_error" and not data.get("action")
                )
            return answers(frame)

        listener = self.listen(wanted, bound=True)
        try:
            async with asyncio.timeout(timeout):
                await self.send(command)
                frame = await self.next(listener)
        except TimeoutError:
            raise RequestError("the Worker did not confirm the request in time", code="timeout") from None
        finally:
            self.unlisten(listener)
        if forbidden(frame):
            raise RequestError(f"this access does not cover {action}", code="forbidden")
        if frame.get("type") in ("action_error", "operation_error"):
            data = frame.get("data") or {}
            raise RequestError(str(data.get("message") or f"the Worker refused {action}"),
                               code=data.get("code"), payload=data)
        return frame

    async def close(self) -> None:
        self._closing = True
        if self._ws is not None:
            await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()
            # The reader ends cancelled; what it raised on the way is the
            # closed socket's, already told to every listener.
            await asyncio.gather(self._reader, return_exceptions=True)

    async def replay_execution(self, execution_id: str, *, after_sequence: int = 0,
                               conversation_session_id: str | None = None) -> dict:
        """Fetch replayable events and snapshot for ``execution_id`` over HTTP."""
        encoded = urllib.parse.quote(execution_id, safe="")
        query = {"after_sequence": str(max(0, int(after_sequence)))}
        if conversation_session_id:
            query["conversation_session_id"] = conversation_session_id
        result = await self.http("GET", f"/api/execution/{encoded}/events?{urllib.parse.urlencode(query)}")
        return result if isinstance(result, dict) else {}

    # -- HTTP ----------------------------------------------------------------

    async def http(self, method: str, path: str, body: dict | None = None) -> Any:
        """One JSON request to the Worker's routes; a refusal raises :class:`RequestError`.

        The trace bound where it is called (``traceparent``) goes with it.
        """
        return await asyncio.to_thread(self._http, method, path, body, _traceparent())

    def _http(self, method: str, path: str, body: dict | None, traceparent: str | None = None) -> Any:
        parsed = urllib.parse.urlsplit(self.endpoint.origin)
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.endpoint.token}",
                   "Host": parsed.netloc, "X-Forwarded-Proto": parsed.scheme}
        if traceparent:
            headers["traceparent"] = traceparent
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.endpoint.origin + path, data=data, method=method,
                                         headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=_REQUEST_TIMEOUT_S * 4) as response:
                text = response.read().decode("utf-8")
                ctype = (response.headers.get("Content-Type") or "").lower()
                if "x-ndjson" in ctype or (ctype and "json" not in ctype):
                    return text
                return json.loads(text) if text else None
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {"error": text}
            if exc.code in (401, 403):
                raise AuthenticationError(f"the Worker refused the credential (HTTP {exc.code})",
                                          code="unauthorized") from exc
            message = payload.get("error") if isinstance(payload, dict) else None
            code = payload.get("code") if isinstance(payload, dict) else None
            raise RequestError(str(message or f"HTTP {exc.code}"), status=exc.code, code=code,
                               payload=payload) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ConnectionLost(f"cannot reach the Worker at {self.endpoint.origin}: {exc}") from exc

    async def stream(self, path: str, *, params: Sequence[tuple[str, str]] = (),
                     last_event_id: str | int | None = None, timeout_s: float | None = 300.0,
                     max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES) -> AsyncIterator[dict[str, Any]]:
        """The server-sent events of ``path``, each as ``{"id", "event", "data"}``.

        ``data`` is parsed JSON when it is JSON. The stream ends when the
        Worker closes it; past ``timeout_s`` seconds (None: no limit) it
        raises :class:`TimeoutError`. ``last_event_id`` resumes after that event.
        """
        import httpx

        headers = {"Accept": "text/event-stream", "Authorization": f"Bearer {self.endpoint.token}"}
        traceparent = _traceparent()
        if traceparent:
            headers["traceparent"] = traceparent
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        limit = float(timeout_s) if timeout_s and timeout_s > 0 else None
        deadline = time.monotonic() + limit if limit else None
        parser = _EventStreamParser(max_frame_bytes=max_frame_bytes)
        try:
            async with httpx.AsyncClient(base_url=self.endpoint.origin, trust_env=False,
                                         follow_redirects=False) as client:
                async with client.stream("GET", path, headers=headers, params=list(params),
                                         timeout=httpx.Timeout(None, connect=10.0, read=limit)) as resp:
                    if resp.status_code >= 400:
                        _raise_for_response(resp.status_code, await resp.aread())
                    async for line in resp.aiter_lines():
                        if deadline is not None and time.monotonic() > deadline:
                            raise TimeoutError(f"the event stream ran past {timeout_s}s")
                        frame = parser.feed(line)
                        if frame is not None:
                            yield frame
                    tail = parser.flush()
                    if tail is not None:
                        yield tail
        except httpx.ReadTimeout as exc:
            raise TimeoutError(f"the event stream ran past {timeout_s}s") from exc
        except httpx.TransportError as exc:
            raise ConnectionLost(f"cannot reach the Worker at {self.endpoint.origin}: {exc}") from exc


def _traceparent() -> str | None:
    from openprogram.state.trace_context import current_traceparent

    return current_traceparent()


def _raise_for_response(status: int, raw: bytes) -> None:
    text = raw.decode("utf-8", errors="replace")
    try:
        payload: Any = json.loads(text) if text else {}
    except ValueError:
        payload = {"error": text[:512]}
    if status in (401, 403):
        raise AuthenticationError(f"the Worker refused the credential (HTTP {status})", code="unauthorized")
    message = payload.get("error") if isinstance(payload, dict) else None
    code = payload.get("code") if isinstance(payload, dict) else None
    raise RequestError(str(message or f"HTTP {status}"), status=status, code=code, payload=payload)


class _EventStreamParser:
    """Server-sent event lines in, one frame per blank line out; an oversized frame raises."""

    def __init__(self, *, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES) -> None:
        self._max = max(1024, int(max_frame_bytes))
        self._reset()

    def _reset(self) -> None:
        self._id: str | None = None
        self._event = "message"
        self._data: list[str] = []
        self._size = 0

    def feed(self, line: str) -> dict[str, Any] | None:
        clean = line.rstrip("\r\n")
        if not clean:
            return self.flush()
        if clean.startswith(":"):
            return None
        self._size += len(clean.encode("utf-8"))
        if self._size > self._max:
            raise RequestError("a server-sent event exceeded max_frame_bytes", status=502,
                               code="sse_frame_too_large")
        field_name, _, value = clean.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field_name == "id":
            self._id = value.strip()
        elif field_name == "event" and value.strip():
            self._event = value.strip()
        elif field_name == "data":
            self._data.append(value)
        return None

    def flush(self) -> dict[str, Any] | None:
        if not self._data and self._id is None and self._event == "message":
            self._size = 0
            return None
        raw = "\n".join(self._data)
        data: Any = raw
        if raw:
            try:
                data = json.loads(raw)
            except ValueError:
                data = raw
        frame = {"id": self._id, "event": self._event, "data": data}
        self._reset()
        return frame


def client_identity() -> dict[str, str]:
    """Who sends a ``chat`` command."""
    from openprogram.host._platform.environment import package_version

    version = package_version()
    return {"name": CLIENT_NAME, **({"version": version} if version else {})}
