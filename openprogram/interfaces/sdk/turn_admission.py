"""One chat request's ownership, acknowledgement deadline and permitted retransmission."""
from __future__ import annotations

import asyncio
import json
import uuid
from copy import deepcopy
from typing import Any

from openprogram.interfaces.sdk.connection import Connection, Transmission
from openprogram.interfaces.sdk.errors import RequestError, TurnRefused

_ACK_TIMEOUT_S = 30.0
ActiveRequests = dict[tuple[str, str], dict[str, Any]]


class TurnAdmission:
    """Keep admission independent of when callers start consuming events or results."""

    def __init__(self, session_id: str, request_id: str, timeout: float | None):
        self.key = session_id, request_id
        #: The ``request_id`` of the current transmission. Each write has its
        #: own, so an answer to an earlier one cannot end this one.
        self.transport_id = ""
        #: The command was written again, after an answer that left it open.
        self.repeated = False
        self._active: ActiveRequests | None = None
        self._wire: Transmission | None = None
        self._retry_at: float | None = None
        self._ack_by: float | None = None
        self._expires = asyncio.get_running_loop().time() + timeout if timeout is not None else None

    def claim(self, command: dict, active: ActiveRequests | None) -> None:
        """Two listeners with the same key could both accept the same private receipt."""
        if command.get("action") != "chat" or (command.get("session_id"), command.get("client_request_id")) != self.key:
            raise ValueError("turn middleware cannot change the action, session or client_request_id")
        if active is None:
            return
        if self.key in active:
            if active[self.key] != command:
                raise TurnRefused("the request ID belongs to another command", code="request_conflict")
            raise RequestError("this client is already following the request", code="request_pending")
        active[self.key] = deepcopy(command)
        self._active = active

    def release(self) -> None:
        if self._active is not None:
            self._active.pop(self.key, None)
            self._active = None
        self.admitted()

    def stop(self) -> None:
        self._wire = None
        self._retry_at = None

    def admitted(self) -> None:
        self.stop()
        self._ack_by = None

    def pending(self, delay_ms: Any) -> None:
        if self._wire is not None and self._retry_at is None and type(delay_ms) is int and 0 <= delay_ms <= 30_000:
            self._retry_at = asyncio.get_running_loop().time() + delay_ms / 1000

    def _timeout(self) -> RequestError:
        return RequestError("turn timed out with an unknown outcome", code="timeout",
                            payload={"session_id": self.key[0], "client_request_id": self.key[1]})

    def _transmission(self, command: dict) -> dict:
        self.transport_id = uuid.uuid4().hex
        return {**command, "request_id": self.transport_id}

    async def send(self, connection: Connection, command: dict) -> None:
        self._ack_by = asyncio.get_running_loop().time() + _ACK_TIMEOUT_S
        if self._expires is not None:
            self._ack_by = min(self._ack_by, self._expires)
        if self._ack_by <= asyncio.get_running_loop().time():
            raise self._timeout()
        try:
            async with asyncio.timeout_at(self._ack_by):
                self._wire = await connection.send(self._transmission(command))
        except TimeoutError:
            raise self._timeout() from None

    async def next(self, connection: Connection, listener, end_by: float | None) -> dict | None:
        """One reader owns expiry and the retry. No timer can outlive its turn."""
        loop = asyncio.get_running_loop()
        while True:
            now = loop.time()
            if end_by is not None and now >= end_by:
                return None
            expiry = self._ack_by if self._ack_by is not None else self._expires
            if expiry is not None and now >= expiry:
                raise self._timeout()
            if self._retry_at is None and expiry is None and end_by is None:
                return await connection.next(listener)
            wake = min(t for t in (self._retry_at, expiry, end_by) if t is not None)
            try:
                # Always drain an already buffered acknowledgement before repeating,
                # even if the Worker specified an immediate retry.
                async with asyncio.timeout_at(wake):
                    return await connection.next(listener)
            except TimeoutError:
                pass
            if self._retry_at is not None and self._retry_at <= loop.time():
                frame = self._wire
                self.stop()
                if frame is not None and self._ack_by is not None and loop.time() < self._ack_by:
                    try:
                        async with asyncio.timeout_at(self._ack_by):
                            # Built from what was written: the caller may have
                            # changed the lists of its command since.
                            repeat = self._transmission(json.loads(frame.payload))
                            self.repeated = True
                            await connection.write(Transmission(
                                frame.socket, json.dumps(repeat, ensure_ascii=False)))
                    except TimeoutError:
                        raise self._timeout() from None
