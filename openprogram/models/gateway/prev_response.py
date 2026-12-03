"""``previous_response_id`` over HTTP: the conversation a Responses client names.

After yetone/magpie ``internal/gateway/prev_response.go`` (MIT License,
Copyright (c) yetone). A Responses client may send only a turn's new input
and name the response it follows, as OpenAI's own API lets it. The gateway
keeps each response it gave such a client, its input and its output items,
under the response's id, and a request that names one is given the
conversation whole before anything reads it. An id it doesn't hold is
answered as OpenAI answers one: 400 ``previous_response_not_found``.

What is kept is kept in memory alone, for :data:`TTL` and within
:data:`CAP` bytes (the oldest dropped first), under the key the request
presented: one key never reads another's responses. A request saying
``"store": false`` (Codex over HTTP, which sends the whole conversation
each turn) has nothing kept. The WebSocket keeps its own turns
(``responses_ws.py``).
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any, AsyncIterator, Callable, Optional

from .conversion import GatewayError

#: How long a response is kept (magpie ``prevTTL``).
TTL = 6 * 3600.0
#: The most bytes kept in all (magpie ``prevCap``).
CAP = 256 << 20


class Store:
    """The responses kept, newest last."""

    def __init__(self, cap: int = CAP, ttl: float = TTL, now: Callable[[], float] = time.monotonic) -> None:
        self.cap, self.ttl, self.now = cap, ttl, now
        self._turns: "OrderedDict[tuple[str, str], tuple[float, list[Any], int]]" = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def get(self, scope: str, response_id: str) -> Optional[list[Any]]:
        with self._lock:
            found = self._turns.get((scope, response_id))
            if found is None:
                return None
            if self.now() - found[0] > self.ttl:
                self._drop((scope, response_id))
                return None
            self._turns.move_to_end((scope, response_id))
            return found[1]

    def put(self, scope: str, response_id: str, items: list[Any]) -> None:
        size = len(json.dumps(items, ensure_ascii=False, separators=(",", ":")))
        if size > self.cap // 2:
            return  # one turn would push out nearly everything
        with self._lock:
            if (scope, response_id) in self._turns:
                self._drop((scope, response_id))
            self._turns[(scope, response_id)] = (self.now(), items, size)
            self._size += size
            while self._size > self.cap and self._turns:
                self._drop(next(iter(self._turns)))
            while self._turns:
                key = next(iter(self._turns))
                if self.now() - self._turns[key][0] <= self.ttl:
                    break
                self._drop(key)

    def _drop(self, key: tuple[str, str]) -> None:
        _, _, size = self._turns.pop(key)
        self._size -= size

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()
            self._size = 0


#: The responses this process keeps.
responses = Store()


def scope_of(request: Any) -> str:
    """Whose responses a request may name: the key it presented (a digest of
    it), else this computer's owner (magpie ``prevScope``)."""
    from .attribution import _presented_keys
    keys = _presented_keys(request.headers, getattr(request, "query_params", None))
    if not keys:
        return "owner"
    return "key:" + hashlib.sha256(keys[0].encode("utf-8")).hexdigest()[:32]


def input_items(raw: Any) -> Optional[list[Any]]:
    """A Responses input as items: a string is one user message; ``None`` for
    an input that is neither (magpie ``prevInput``)."""
    if isinstance(raw, str):
        return [{"type": "message", "role": "user", "content": raw}]
    if isinstance(raw, list):
        return list(raw)
    return None


def take(body: Any, scope: str, store: Store = responses) -> tuple[Any, Optional[Callable[[dict[str, Any]], None]]]:
    """``body`` with the conversation a ``previous_response_id`` names put in
    front of its input, and the function that keeps the response once it is
    whole (``None`` when nothing is kept: ``store`` false, or an input that
    isn't items). An id not held is refused as OpenAI refuses it."""
    if not isinstance(body, dict):
        return body, None
    fresh = input_items(body.get("input"))
    previous = body.get("previous_response_id")
    prior: list[Any] = []
    if isinstance(previous, str) and previous:
        held = store.get(scope, previous)
        if held is None:
            raise GatewayError(400, "invalid_request", f"Previous response with id '{previous}' not found.",
                               code="previous_response_not_found", param="previous_response_id")
        if fresh is None:
            raise GatewayError(400, "invalid_request", "input is neither text nor a list of items")
        prior = held
    if "previous_response_id" in body:
        body = {k: v for k, v in body.items() if k != "previous_response_id"}
    if fresh is None:
        return body, None
    whole = prior + fresh
    if prior:
        body = {**body, "input": whole}
    if body.get("store") is False:
        return body, None

    def keep(response: dict[str, Any]) -> None:
        if not isinstance(response, dict) or response.get("status") not in ("completed", "incomplete"):
            return
        response_id, output = response.get("id"), response.get("output")
        if isinstance(response_id, str) and response_id and isinstance(output, list):
            store.put(scope, response_id, whole + output)
    return body, keep


async def kept_stream(events: AsyncIterator[bytes], keep: Callable[[dict[str, Any]], None]) -> AsyncIterator[bytes]:
    """A Responses stream as it goes to the client, the response its
    ``response.completed`` (or ``response.incomplete``) event gives kept."""
    async for chunk in events:
        yield chunk
        text = chunk.decode("utf-8", "replace")
        if "response.completed" not in text and "response.incomplete" not in text:
            continue
        for line in text.split("\n"):
            if not line.startswith("data: "):
                continue
            try:
                event = json.loads(line[6:])
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") in ("response.completed", "response.incomplete"):
                keep(event.get("response") or {})
