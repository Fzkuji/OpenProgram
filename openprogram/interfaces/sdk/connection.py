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
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from openprogram.interfaces.sdk.errors import (
    AuthenticationError,
    ConnectionLost,
    RequestError,
    WorkerNotFound,
)

#: The name the SDK gives itself in a ``chat`` command (``handshake.client_identity``).
CLIENT_NAME = "openprogram-sdk"

_CONNECT_TIMEOUT_S = 10.0
_REQUEST_TIMEOUT_S = 30.0
_START_TIMEOUT_S = 60.0
_START_POLL_S = 0.5
# The last frame the Worker sends a new socket before it reads commands.
_READY_FRAME = "worker_capabilities"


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


class _Listener:
    """Frames one waiter wants, queued in arrival order."""

    def __init__(self, wants: Callable[[dict], bool]) -> None:
        self.wants = wants
        self.queue: asyncio.Queue = asyncio.Queue()


class Connection:
    """The socket, its reader and the HTTP requests, on one event loop."""

    def __init__(self, endpoint: Endpoint) -> None:
        self.endpoint = endpoint
        self.server: dict = {}
        self.capabilities: frozenset[str] = frozenset()
        self._ws = None
        self._reader: asyncio.Task | None = None
        self._listeners: list[_Listener] = []
        self._closed: ConnectionLost | None = None

    # -- the socket ----------------------------------------------------------

    async def connect(self) -> None:
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus, WebSocketException

        try:
            self._ws = await connect(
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
        ready = self.listen(lambda frame: frame.get("type") == _READY_FRAME)
        self._reader = asyncio.create_task(self._read(), name="openprogram-sdk-reader")
        try:
            frame = await self.next(ready, timeout=_CONNECT_TIMEOUT_S)
        finally:
            self.unlisten(ready)
        self._note_server(frame)

    def _note_server(self, frame: dict) -> None:
        server = frame.get("server") if isinstance(frame.get("server"), dict) else {}
        names = {name for name, on in (frame.get("data") or {}).items() if on is True}
        names |= {name for name in server.get("capabilities") or () if isinstance(name, str)}
        self.server = server
        self.capabilities = frozenset(names)

    async def _read(self) -> None:
        from websockets.exceptions import ConnectionClosed

        reason = "the Worker closed the connection"
        try:
            async for raw in self._ws:
                try:
                    frame = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("type") == _READY_FRAME:
                    self._note_server(frame)
                for listener in list(self._listeners):
                    try:
                        wanted = listener.wants(frame)
                    except Exception:  # noqa: BLE001 - a malformed frame is no one's
                        wanted = False
                    if wanted:
                        listener.queue.put_nowait(frame)
        except ConnectionClosed as exc:
            reason = f"the Worker closed the connection ({exc})"
        except asyncio.CancelledError:
            reason = "the client closed the connection"
            raise
        finally:
            self._closed = ConnectionLost(reason)
            for listener in list(self._listeners):
                listener.queue.put_nowait(self._closed)

    def listen(self, wants: Callable[[dict], bool]) -> _Listener:
        """Start keeping the frames ``wants`` accepts, from now on."""
        listener = _Listener(wants)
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

    async def send(self, command: dict) -> None:
        from websockets.exceptions import ConnectionClosed

        if self._closed is not None:
            raise ConnectionLost(str(self._closed))
        try:
            await self._ws.send(json.dumps(command, ensure_ascii=False))
        except ConnectionClosed as exc:
            raise ConnectionLost(f"the Worker closed the connection ({exc})") from exc

    async def ask(self, command: dict, answers: Callable[[dict], bool], *,
                  timeout: float = _REQUEST_TIMEOUT_S) -> dict:
        """Send ``command`` and return the first frame ``answers`` accepts.

        A refusal of the action (``operation_error`` naming it,
        ``action_error``) raises :class:`RequestError`.
        """
        action = command.get("action")

        def wanted(frame: dict) -> bool:
            if frame.get("type") == "action_error":
                return True
            if frame.get("type") == "operation_error":
                return (frame.get("data") or {}).get("action") == action
            return answers(frame)

        listener = self.listen(wanted)
        try:
            await self.send(command)
            frame = await self.next(listener, timeout=timeout)
        finally:
            self.unlisten(listener)
        if frame.get("type") in ("action_error", "operation_error"):
            data = frame.get("data") or {}
            raise RequestError(str(data.get("message") or f"the Worker refused {action}"),
                               code=data.get("code"), payload=data)
        return frame

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()
            # The reader ends cancelled; what it raised on the way is the
            # closed socket's, already told to every listener.
            await asyncio.gather(self._reader, return_exceptions=True)

    # -- HTTP ----------------------------------------------------------------

    async def http(self, method: str, path: str, body: dict | None = None) -> Any:
        """One JSON request to the Worker's routes; a refusal raises :class:`RequestError`."""
        return await asyncio.to_thread(self._http, method, path, body)

    def _http(self, method: str, path: str, body: dict | None) -> Any:
        parsed = urllib.parse.urlsplit(self.endpoint.origin)
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.endpoint.token}",
                   "Host": parsed.netloc, "X-Forwarded-Proto": parsed.scheme}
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


def client_identity() -> dict[str, str]:
    """Who sends a ``chat`` command."""
    from openprogram.host._platform.environment import package_version

    version = package_version()
    return {"name": CLIENT_NAME, **({"version": version} if version else {})}
