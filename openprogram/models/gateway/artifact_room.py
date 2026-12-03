"""An artifact page's room on this computer: ``room``.

After yetone/magpie ``internal/gateway/artifacts_room.go`` (``roomHub``,
``roomConn``, ``handle``, ``leave``, ``gone``, ``artifactLive``,
``roomDepth``, ``roomTooBig``) (MIT License, Copyright (c) yetone).

Whoever has an artifact's page open now, in another tab or window here,
is in its room. A page sends ``join``, ``leave``, ``emit`` and
``presence`` (``{t, room, ref, topic, data, patch}``) over the socket
``<page>/_api/live?t=<token>`` and hears ``hi``, ``joined``, ``peer``,
``gone``, ``msg`` and ``error``. Everyone here is the artifact's owner, so
every peer ``isMe``, and a page's own socket is its ``sameTab``. Nothing
is kept: a room is the sockets open now, and goes with the last of them.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import time
from typing import Any, Optional

from . import artifact_store as store

MAX_MESSAGE = 64 << 10
MAX_DATA = 4096
MAX_DEPTH = 8
MAX_ROOMS = 16
MAX_PEERS = 200
RATE, BURST = 40.0, 80.0
QUEUE = 256
POLL = 2.0

_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,47}$")
_TOPIC = re.compile(r"^[a-z][a-z0-9_.-]{0,47}$")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def depth(value: Any, d: int = 0) -> int:
    if d > MAX_DEPTH:
        return d
    if isinstance(value, dict):
        return max([d + 1] + [depth(x, d + 1) for x in value.values()])
    if isinstance(value, list):
        return max([d + 1] + [depth(x, d + 1) for x in value])
    return d


def too_big(value: Any) -> bool:
    return depth(value) > MAX_DEPTH or len(_json(value).encode()) > MAX_DATA


class Conn:
    """One page's socket."""

    def __init__(self, ident: str, by: Optional[str]) -> None:
        self.sid = "p_" + secrets.token_hex(8)
        self.by = by
        self.art = ident
        self.out: asyncio.Queue[str] = asyncio.Queue(maxsize=QUEUE)
        self.dead = asyncio.Event()
        self.tokens, self.at = BURST, 0.0

    def send(self, message: dict[str, Any]) -> None:
        if self.dead.is_set():
            return
        try:
            self.out.put_nowait(_json(message))
        except asyncio.QueueFull:
            self.dead.set()  # this far behind it has lost messages: it joins again

    def allowed(self) -> bool:
        now = time.monotonic()
        if not self.at:
            self.at = now
        self.tokens = min(BURST, self.tokens + (now - self.at) * RATE)
        self.at = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class _Member:
    def __init__(self, seq: int) -> None:
        self.presence: dict[str, Any] = {}
        self.updated = int(time.time() * 1000)
        self.seq = seq


class Hub:
    """Every artifact's rooms, ``""`` its lobby."""

    def __init__(self) -> None:
        self.arts: dict[str, dict[str, dict[Conn, _Member]]] = {}
        self.seq = 0

    def _peer(self, c: Conn, m: _Member, to: Conn) -> dict[str, Any]:
        return {"peer": c.sid, "by": c.by, "isMe": True, "sameTab": c is to, "kind": "viewer", "guest": False,
                "presence": m.presence, "updatedAt": m.updated}

    @staticmethod
    def _tell(room: dict[Conn, _Member], skip: Optional[Conn], make) -> None:
        for to in list(room):
            if to is not skip:
                to.send(make(to))

    def handle(self, c: Conn, raw: str) -> None:
        def fail(code: str, message: str, ref: Any = None) -> None:
            out = {"t": "error", "code": code, "message": message}
            if ref is not None:
                out["ref"] = ref
            c.send(out)
        if len(raw.encode()) > MAX_MESSAGE:
            return fail("invalid_argument", "a message is text, at most 64 KiB")
        try:
            m = json.loads(raw)
        except ValueError:
            m = None
        if not isinstance(m, dict):
            return fail("invalid_argument", "a message is a JSON object")
        ref = m.get("ref") if isinstance(m.get("ref"), (str, int, float)) and not isinstance(m.get("ref"), bool) \
            else None
        name = m.get("room") if isinstance(m.get("room"), str) else ""
        if name and not _NAME.match(name):
            return fail("invalid_argument", "a room's name is ^[a-z0-9][a-z0-9_.-]{0,47}$", ref)
        art = self.arts.setdefault(c.art, {})
        room = art.get(name)
        cur = room.get(c) if room else None
        kind = m.get("t")
        if kind == "join":
            if cur is None:
                if name and sum(1 for k, r in art.items() if k and c in r) >= MAX_ROOMS:
                    return fail("limit_reached", "a page is in 16 rooms at most", ref)
                if room is not None and len(room) >= MAX_PEERS:
                    return fail("limit_reached", "a room holds 200 pages at most", ref)
                if room is None:
                    room = art[name] = {}
                self.seq += 1
                cur = room[c] = _Member(self.seq)
                joined = cur
                self._tell(room, c, lambda to: {"t": "peer", "room": name, "peer": self._peer(c, joined, to)})
            peers = [self._peer(p, room[p], c) for p in sorted(room, key=lambda p: room[p].seq)]
            c.send({"t": "joined", "ref": ref, "room": name, "peers": peers})
        elif kind == "leave":
            if cur is not None:
                self._leave(art, name, c)
        elif kind == "presence":
            if cur is None:
                return fail("invalid_argument", "join the room first", ref)
            patch = m.get("patch")
            if not isinstance(patch, dict):
                return fail("invalid_argument", "a presence patch is an object", ref)
            if not c.allowed():
                return fail("rate_limited", "presence is held to about 40 a second", ref)
            merged = dict(cur.presence)
            for k, v in patch.items():
                if k in ("__proto__", "constructor", "prototype"):
                    return fail("invalid_argument", k + " can't be a key", ref)
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
            if too_big(merged):
                return fail("invalid_argument", "presence is 4096 bytes of JSON at most, 8 deep", ref)
            cur.presence, cur.updated = merged, int(time.time() * 1000)
            now = cur
            self._tell(room, c, lambda to: {"t": "peer", "room": name, "peer": self._peer(c, now, to)})
        elif kind == "emit":
            if cur is None:
                return fail("invalid_argument", "join the room first", ref)
            topic = m.get("topic")
            if not isinstance(topic, str) or not _TOPIC.match(topic):
                return fail("invalid_argument", "a topic is ^[a-z][a-z0-9_.-]{0,47}$", ref)
            has = "data" in m
            if has and too_big(m["data"]):
                return fail("invalid_argument", "data is 4096 bytes of JSON at most, 8 deep", ref)
            if not c.allowed():
                return fail("rate_limited", "emits are held to about 40 a second", ref)

            def msg(to: Conn) -> dict[str, Any]:
                out = {"t": "msg", "room": name, "topic": topic, "from": {
                    "peer": c.sid, "by": c.by, "isMe": True, "sameTab": c is to, "kind": "viewer", "guest": False}}
                if has:
                    out["data"] = m["data"]
                return out
            self._tell(room, None, msg)
        else:
            fail("invalid_argument", "no such message", ref)

    def _leave(self, art: dict[str, dict[Conn, _Member]], name: str, c: Conn) -> None:
        room = art.get(name) or {}
        room.pop(c, None)
        if not room:
            art.pop(name, None)
            return
        self._tell(room, None, lambda to: {"t": "gone", "room": name, "peer": c.sid})

    def gone(self, c: Conn) -> None:
        art = self.arts.get(c.art)
        if art is None:
            return
        for name in [k for k, r in art.items() if c in r]:
            self._leave(art, name, c)
        if not art:
            self.arts.pop(c.art, None)


rooms = Hub()


async def live(ws: Any, ident: str, by: Optional[str]) -> None:
    """A page's room socket, accepted: it ends when the page goes, the
    artifact does (close 4001), or the server stops (magpie ``artifactLive``)."""
    from starlette.websockets import WebSocketDisconnect

    c = Conn(ident, by)
    c.send({"t": "hi", "sid": c.sid})

    async def read() -> None:
        try:
            while True:
                got = await ws.receive()
                if got.get("type") == "websocket.disconnect":
                    return
                text = got.get("text")
                if text is not None:
                    rooms.handle(c, text)
                elif got.get("bytes") is not None and len(got["bytes"]) > MAX_MESSAGE:
                    return
        except (WebSocketDisconnect, RuntimeError):
            return
        finally:
            c.dead.set()
    reader = asyncio.create_task(read())
    code = 1000
    try:
        while not c.dead.is_set():
            try:
                said = await asyncio.wait_for(c.out.get(), POLL)
            except asyncio.TimeoutError:
                try:
                    store.get(ident)
                except store.NotFound:
                    code = 4001
                    break
                continue
            try:
                await ws.send_text(said)
            except Exception:  # noqa: BLE001 - the page went
                break
    finally:
        rooms.gone(c)
        reader.cancel()
        with contextlib.suppress(Exception):  # already closed
            await ws.close(code)


__all__ = ["Conn", "Hub", "MAX_MESSAGE", "depth", "live", "rooms", "too_big"]
