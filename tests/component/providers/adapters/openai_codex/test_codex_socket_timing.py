"""A Codex turn on the WebSocket tells the try's trace where its time went.

As magpie's ``socketTrace`` tells its client trace: a new socket's first turn
carries the dial's name resolution, connect and the handshake's round trip
(``pool``); a turn on the kept socket is ``reused``, none of those spent; each
has its message's write and the wait to the first frame. The stand-in backend
listens on 127.0.0.1 alone and is dialled at ``localhost``, so an address of
the name that refuses (``::1``) is passed over for the next.
"""

from __future__ import annotations

import asyncio
import json

from websockets.asyncio.server import serve

from openprogram.host.security.safe_http import observing_network
from openprogram.models.providers.adapters.openai_codex import websocket_transport as ws

HEADERS = {"Authorization": "Bearer tok", "chatgpt-account-id": "acct"}
USER_1 = {"role": "user", "content": [{"type": "input_text", "text": "first"}]}
USER_2 = {"role": "user", "content": [{"type": "input_text", "text": "second"}]}
REPLY_1 = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "reply 1"}]}


async def _backend(connection) -> None:
    async for raw in connection:
        turn = json.loads(raw)
        n = 1 if "previous_response_id" not in turn else 2
        await connection.send(json.dumps({"type": "response.created", "response": {"id": f"resp_{n}"}}))
        item = {"type": "message", "role": "assistant", "id": f"msg_{n}", "status": "completed",
                "content": [{"type": "output_text", "text": f"reply {n}", "annotations": []}]}
        await connection.send(json.dumps({"type": "response.output_item.done", "item": item}))
        await connection.send(json.dumps({"type": "response.completed", "response": {"id": f"resp_{n}"}}))


async def _receive(connection):
    return await asyncio.wait_for(connection.recv(), 5)


def _body(*items) -> dict:
    return {"model": "gpt-test", "instructions": "Be brief.", "stream": True, "store": False,
            "prompt_cache_key": "chat-1", "input": list(items)}


def test_a_new_socket_and_a_kept_one_tell_their_times(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_CODEX_WEBSOCKET", "1")
    monkeypatch.setenv("NO_PROXY", "*")
    ws._shunned.clear()
    told: list = []

    async def main() -> None:
        async with serve(_backend, "127.0.0.1", 0) as server:
            base = f"http://localhost:{server.sockets[0].getsockname()[1]}"
            try:
                for body in (_body(USER_1), _body(USER_1, REPLY_1, USER_2)):
                    turn = await ws.open_turn(base_url=base, headers=HEADERS, body=body, receive_next=_receive)
                    [event async for event in turn.events(_receive)]
            finally:
                await ws.drain()

    with observing_network(told.append):
        asyncio.run(main())
    assert len(told) == 2
    first, second = told
    assert first.consumer == "provider.openai_codex.websocket"
    assert not first.reused and not first.proxied
    assert first.dns is not None and first.connect is not None and first.pool is not None
    assert first.tls is None  # ws://: no TLS
    assert first.send is not None and first.wait is not None
    assert first.head >= first.wait
    assert second.reused
    assert second.dns is None and second.connect is None and second.pool is None
    assert second.send is not None and second.wait is not None and second.head is not None
