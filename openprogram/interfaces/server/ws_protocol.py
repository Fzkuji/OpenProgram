"""Which connections are compressed, and how the Worker's listeners are configured.

Compression pays for itself on a network. On this computer it only costs: both
ends run here, the server's half on the event loop every window waits for. So a
request made here directly (:func:`owner_auth.direct_from_here`) gets plain
replies and a WebSocket without permessage-deflate, and every other one keeps
both. Doubt counts as a network: a peer or Host that is not loopback, a proxy's
header, or another computer's Worker that says so although an SSH tunnel makes
it look local.

A listener sleeps while nothing is asked of it (:func:`listener`).
"""
from __future__ import annotations

import asyncio
import contextlib
from email.utils import formatdate
import time
from typing import Any

from openprogram.interfaces.server.owner_auth import direct_from_here

#: Sent by the Worker of another computer with what it forwards here.
REMOTE_HOP_HEADER = "x-openprogram-remote-hop"

#: zlib's level for frames to other computers. A conversation of 740 KB costs
#: the loop 9 ms and 200 KB at level 3, 6 to 7 ms and 207 to 218 KB at levels 1
#: and 2, 22 ms and 178 KB at the default 6. Over a link of 10, 20, 50 and 100
#: Mbit/s it arrived first at level 3.
REMOTE_FRAME_LEVEL = 3

#: Up to 64 MiB of saved attachments plus 20 MiB of image send versions, base64
#: encoded; the chat handler enforces the decoded per-file and per-turn budgets.
MAX_RECEIVED_BYTES = 128 * 1024 * 1024


def crosses_a_network(scope: Any) -> bool:
    """Whether the other end of this HTTP request or WebSocket may be on another computer."""
    hop = REMOTE_HOP_HEADER.encode("latin-1")
    return (any(name.lower() == hop for name, _ in scope.get("headers") or ())
            or not direct_from_here(scope))


def _protocol() -> type:
    from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol
    from websockets.extensions.permessage_deflate import ServerPerMessageDeflateFactory

    class WorkerWebSocketProtocol(WebSocketProtocol):
        """uvicorn's WebSocket, which decides on compression for each connection."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.available_extensions = [
                ServerPerMessageDeflateFactory(compress_settings={"level": REMOTE_FRAME_LEVEL})]

        def process_extensions(self, headers, available_extensions):  # type: ignore[override]
            # The handshake calls this after process_request has set the scope.
            return super().process_extensions(
                headers, available_extensions if crosses_a_network(self.scope) else None)

    return WorkerWebSocketProtocol


def listener_config(app: Any, host: str, port: int, *, lifespan: str = "auto") -> Any:
    """uvicorn's configuration, the same for each address the Worker listens on."""
    import uvicorn

    return uvicorn.Config(
        app, host=host, port=port, lifespan=lifespan, log_level="warning", access_log=False,  # type: ignore[arg-type]
        ws=_protocol(), ws_max_size=MAX_RECEIVED_BYTES, proxy_headers=False, timeout_graceful_shutdown=1.0)


def listener(config: Any) -> Any:
    """uvicorn's server without its timer.

    uvicorn wakes ten times a second, for as long as it runs, to see
    ``should_exit`` and to write down the time for the Date header. Here
    setting ``should_exit``, from any thread or a signal's handler, wakes it,
    and an answer takes the time when it is made.
    """
    import uvicorn
    from uvicorn.server import ServerState

    class State(ServerState):
        _made: tuple[int, list[tuple[bytes, bytes]]] = (0, [])

        @property
        def default_headers(self) -> list[tuple[bytes, bytes]]:  # type: ignore[override]
            now = int(time.time())
            if self._made[0] != now:
                date = [(b"date", formatdate(now, usegmt=True).encode())] if config.date_header else []
                self._made = (now, date + config.encoded_headers)
            return self._made[1]

        @default_headers.setter
        def default_headers(self, _value: Any) -> None:
            """uvicorn's own start value."""

    class Listener(uvicorn.Server):
        _exit = False
        _wake: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None

        def __init__(self) -> None:
            super().__init__(config)
            self.server_state = State()

        @property
        def should_exit(self) -> bool:  # type: ignore[override]
            return self._exit

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self._exit = value
            if value and self._wake is not None:
                loop, asked = self._wake
                with contextlib.suppress(RuntimeError):  # the loop has ended
                    loop.call_soon_threadsafe(asked.set)

        async def main_loop(self) -> None:
            asked = asyncio.Event()
            self._wake = asyncio.get_running_loop(), asked
            if not self._exit:
                await asked.wait()

    return Listener()


__all__ = ["REMOTE_HOP_HEADER", "crosses_a_network", "listener", "listener_config"]
