"""The WebSocket a platform hands messages out on, opened from this machine.

Feishu (long connection) and DingTalk (Stream mode) both give an address for
the app's credentials; the client dials it, answers each message there and
dials again when the platform ends it. No public address is needed. What the
messages look like is each adapter's own.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any, Callable, Optional

from openprogram.interfaces.channels.base import Channel

OPEN_TIMEOUT_SECONDS = 15.0
_STOP_POLL_SECONDS = 0.5


class PlatformEnded(Exception):
    """The platform asks for a new connection; the message is answered first."""

    def __init__(self, answer: str | bytes | None = None) -> None:
        super().__init__("the platform ends this connection")
        self.answer = answer


class Handled:
    """The ids of messages already taken, because a platform may send one twice."""

    LIMIT = 2048

    def __init__(self) -> None:
        self._ids: OrderedDict[str, None] = OrderedDict()

    def __contains__(self, message_id: str) -> bool:
        return message_id in self._ids

    def add(self, message_id: str) -> None:
        if message_id:
            self._ids[message_id] = None
            while len(self._ids) > self.LIMIT:
                self._ids.popitem(last=False)


def read_answer(response: Any) -> dict[str, Any]:
    """The JSON object of an HTTP answer, empty when it is not one."""
    with contextlib.suppress(ValueError):
        parsed = response.json()
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def run(channel: Channel, stop: threading.Event, address: Callable[[], str],
        answer: Callable[[str | bytes], str | bytes | None], *,
        ping: Optional[Callable[[], tuple[bytes, float]]] = None) -> None:
    """Receive until ``stop``; raise when a connection fails or ends soon after it began.

    ``answer`` handles one message and gives the reply to it; it returns only
    after the message is saved, because the platform sends an unanswered one
    again. ``ping`` gives the platform's own keep-alive message and the
    seconds until the next one.
    """
    # Loaded here, on the channel's own thread, before its event loop starts.
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    from openprogram.host.security.http_proxy import proxy_for_url
    from openprogram.host.security.websocket_proxy import client_connection

    while not stop.is_set():
        url = address()
        opened = connect(url, open_timeout=OPEN_TIMEOUT_SECONDS, proxy=proxy_for_url(url),
                         create_connection=client_connection())
        began = time.monotonic()
        asked = asyncio.run(_receive(channel, stop, opened, ConnectionClosed, answer, ping))
        if not (stop.is_set() or asked or time.monotonic() - began >= channel.HEALTHY_RUN_SECONDS):
            raise ConnectionError("the platform closed the connection")


async def _receive(channel: Channel, stop: threading.Event, opened: Any, closed: type[Exception],
                   answer: Callable[[str | bytes], str | bytes | None],
                   ping: Optional[Callable[[], tuple[bytes, float]]]) -> bool:
    """One connection; whether the platform asked for the next one."""
    async with opened as socket:
        channel.connected()

        async def end_when_stopped() -> None:
            while not stop.is_set():  # noqa: ASYNC110 - a threading.Event set from another thread
                await asyncio.sleep(_STOP_POLL_SECONDS)
            await socket.close()

        async def keep_alive() -> None:
            while ping is not None:
                message, pause = ping()
                await socket.send(message)
                await asyncio.sleep(pause)

        beside = [asyncio.create_task(end_when_stopped()), asyncio.create_task(keep_alive())]
        try:
            while True:
                with channel.waiting_for_platform():
                    message = await socket.recv()
                try:
                    reply = await asyncio.to_thread(answer, message)
                except PlatformEnded as ended:
                    if ended.answer is not None:
                        await socket.send(ended.answer)
                    return True
                if reply is not None:
                    await socket.send(reply)
        except closed:
            return False
        finally:
            for task in beside:
                task.cancel()
            await asyncio.gather(*beside, return_exceptions=True)


def json_object(raw: Any) -> dict[str, Any]:
    """``raw`` as a JSON object, or an empty one."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


__all__ = ["Handled", "PlatformEnded", "json_object", "read_answer", "run"]
