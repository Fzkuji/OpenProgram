"""The passage ``/via/<machine>/``, between real listeners on this computer.

Three stand-in Workers: ``here``, which the client is paired with, ``there``,
which only ``here`` is paired with, and ``beyond``, paired with ``there``. Each
has the owner check, the passage and the listener of a real one, and routes that
answer with what they received.
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import random
import socket
import time
import zlib
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from openprogram.interfaces.server import rbac
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.remote_machines import forward, links, passage
from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER, listener, listener_config

FILE = random.Random(7).randbytes(3_000_000)
PICTURE = b"\x89PNG\r\n\x1a\n" + random.Random(8).randbytes(200_000)
HISTORY = json.dumps({"type": "session_loaded", "data": {"text": "长对话 \u2028 " * 60_000}}, ensure_ascii=False)


class Worker:
    """A Worker with a port of its own; what reached it, and what is open on it."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.requests: list[SimpleNamespace] = []
        self.sockets: list[SimpleNamespace] = []
        self.cut = asyncio.Event()

    async def start(self) -> None:
        taken = socket.socket()
        taken.bind(("127.0.0.1", 0))
        self.port = taken.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.auth = OwnerAuthState.from_raw_token(
            random.Random(self.name).randbytes(32), owner_principal_id="owner/install/0123456789abcdef",
            bind_host="127.0.0.1", port=self.port, allowed_origins=())
        app = Starlette(routes=[
            WebSocketRoute("/ws", self._socket),
            Mount(passage.PREFIX, app=passage.passage),
            Route("/files/raw", self._file),
            Route("/api/slow", self._slow),
            Route("/api/polled", self._polled),
            Route("/{path:path}", self._echo, methods=["GET", "POST", "PUT", "DELETE"]),
        ])
        self._server = listener(listener_config(
            OwnerAuthMiddleware(app, auth_state=self.auth), "127.0.0.1", self.port, lifespan="off"))
        self._serving = asyncio.create_task(self._server.serve(sockets=[taken]))
        while not self._server.started:
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        self._server.should_exit = True
        self._server.force_exit = True
        await self._serving

    def device(self) -> str:
        """The credential of a device paired with this Worker now."""
        code, _ = self.auth.devices.create_pairing()
        return self.auth.devices.redeem(code)[1]

    def _note(self, scope, **more) -> SimpleNamespace:
        seen = SimpleNamespace(
            path=scope["raw_path"].decode(), query=scope.get("query_string", b"").decode(),
            headers=[(name.decode(), value.decode()) for name, value in scope["headers"]], **more)
        return seen

    async def _echo(self, request):
        seen = self._note(request.scope, body=await request.body())
        self.requests.append(seen)
        return JSONResponse({"at": self.name, "bytes": len(seen.body), "crc": zlib.crc32(seen.body)},
                            headers={"set-cookie": "theirs=1", "x-kept": "yes"})

    async def _file(self, request):
        self.requests.append(self._note(request.scope, body=b""))
        name = request.query_params.get("path", "")
        content = PICTURE if name.endswith(".png") else FILE
        if request.headers.get("range") == "bytes=100-299":
            return Response(content[100:300], 206, {"content-range": f"bytes 100-299/{len(content)}"},
                            "application/octet-stream")
        return Response(content, media_type="image/png" if name.endswith(".png") else "application/octet-stream")

    async def _slow(self, request):
        async def parts():
            try:
                while True:
                    yield b"part"
                    await asyncio.sleep(0.02)
            finally:
                self.cut.set()

        return StreamingResponse(parts(), media_type="application/octet-stream")

    async def _polled(self, request):
        """Parts for as long as the client is there, which is asked before each."""
        async def parts():
            while not await request.is_disconnected():
                yield b"part"
                await asyncio.sleep(0.01)
            self.cut.set()

        async def silent():
            while not await request.is_disconnected():
                await asyncio.sleep(0.01)
            self.cut.set()
            return Response()

        return await silent() if "silent" in request.query_params else StreamingResponse(parts())

    async def _socket(self, ws):
        await ws.accept()
        seen = self._note(ws.scope, frames=[], code=None, ws=ws)
        self.sockets.append(seen)
        await ws.send_text(json.dumps({"type": "worker_capabilities", "server": {"host": {"name": self.name}}}))
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(message.get("code") or 1000)
                frame = message.get("text") if message.get("text") is not None else message.get("bytes")
                seen.frames.append(frame)
                if frame == "history":
                    await ws.send_text(HISTORY)
                elif isinstance(frame, bytes):
                    await ws.send_bytes(frame)
                elif frame.startswith("close "):
                    await ws.close(int(frame.split()[1]))
                    return
                else:
                    await ws.send_text(frame)
        except WebSocketDisconnect as exc:
            seen.code = exc.code


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def workers(monkeypatch, tmp_path):
    """The three Workers; ``here`` reaches ``there`` as ``studio``, ``there`` reaches ``beyond`` as ``beyond``."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    rbac.reset_api_key_store()
    here, there, beyond = (Worker(name) for name in ("here", "there", "beyond"))
    for worker in (here, there, beyond):
        await worker.start()
    pairs = {"studio": ([there.origin], there.device()), "beyond": ([beyond.origin], beyond.device())}

    def paired(machine_id: str):
        if machine_id not in pairs:
            raise passage._Refused(404, "machine_unknown")
        return pairs[machine_id]

    monkeypatch.setattr(passage, "_paired", paired)
    monkeypatch.setattr(passage, "_clients", {})  # Each test has an event loop of its own.
    yield SimpleNamespace(here=here, there=there, beyond=beyond, pairs=pairs, phone=here.device(),
                          via=f"{here.origin}/via/studio")
    for worker in (here, there, beyond):
        await worker.stop()
    rbac.reset_api_key_store()


def bearer(token: str, **more: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **more}


def ws(origin: str, token: str, **more):
    return connect(origin.replace("http", "ws", 1) + "/ws", additional_headers=bearer(token, **more), proxy=None,
                   max_size=None)


@contextlib.asynccontextmanager
async def http():
    async with httpx.AsyncClient(trust_env=False, timeout=20) as client:
        yield client


async def until(met, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not met():
        assert time.monotonic() < deadline, "it did not happen"
        await asyncio.sleep(0.01)


# ---- the same bytes -------------------------------------------------------------


@pytest.mark.anyio
async def test_a_file_a_picture_and_a_part_are_the_bytes_of_a_direct_connection(workers):
    direct = bearer(workers.there.device())
    async with http() as client:
        for path, more in (("/files/raw?path=a.bin", {}), ("/files/raw?path=b.png", {}),
                           ("/files/raw?path=a.bin", {"Range": "bytes=100-299"})):
            asked = await client.get(workers.there.origin + path, headers={**direct, **more})
            came = await client.get(workers.via + path, headers=bearer(workers.phone, **more))
            assert (came.status_code, came.content) == (asked.status_code, asked.content)
            for name in ("content-type", "content-length", "content-range"):
                assert came.headers.get(name) == asked.headers.get(name)


@pytest.mark.anyio
@pytest.mark.parametrize("chunked", [False, True])
async def test_an_upload_arrives_unchanged(workers, chunked):
    async def parts():
        for start in range(0, len(FILE), 250_000):
            yield FILE[start:start + 250_000]

    async with http() as client:
        answer = await client.post(f"{workers.via}/api/files/upload?name=%E4%B8%AD%20a%2Fb+c&x=[1]",
                                   content=parts() if chunked else FILE, headers=bearer(workers.phone))
    assert answer.json() == {"at": "there", "bytes": len(FILE), "crc": zlib.crc32(FILE)}
    [seen] = workers.there.requests
    assert (seen.path, seen.query) == ("/api/files/upload", "name=%E4%B8%AD%20a%2Fb+c&x=[1]")
    assert answer.headers["x-kept"] == "yes" and "set-cookie" not in answer.headers


@pytest.mark.anyio
async def test_an_encoded_part_of_a_path_stays_encoded(workers):
    async with http() as client:
        await client.delete(f"{workers.via}/api/sessions/a%2Fb%20c", headers=bearer(workers.phone))
    assert workers.there.requests[0].path == "/api/sessions/a%2Fb%20c"


@pytest.mark.anyio
async def test_the_frames_of_a_chat_are_those_of_a_direct_connection(workers):
    sent = ["ping", '{"action": "chat", "text": "你好 \\u2028"}', "history", b"\x00\xff bytes", " spaces kept "]

    async def talk(origin, token) -> list:
        async with ws(origin, token) as page:
            answers = [await page.recv()]
            for frame in sent:
                await page.send(frame)
                answers.append(await page.recv())
            return answers

    direct = await talk(workers.there.origin, workers.there.device())
    assert await talk(workers.via, workers.phone) == direct
    assert workers.there.sockets[0].frames == workers.there.sockets[1].frames == sent
    assert direct[3] == HISTORY


# ---- whose credential ------------------------------------------------------------


@pytest.mark.anyio
async def test_the_clients_credential_reaches_no_other_computer(workers):
    own = bearer(workers.phone, **{
        "Cookie": f"session={workers.phone}", "X-Api-Key": workers.phone, "X-Copy": f"it is {workers.phone}",
        "X-Forwarded-For": "10.0.0.9", "Origin": workers.here.origin, "Connection": "keep-alive, X-Mine", "X-Mine": "1",
        "X-OpenProgram-Session-Id": "s1"})
    async with http() as client:
        assert (await client.get(f"{workers.via}/api/x", headers=own)).status_code == 200
        escaped = "%6F" + workers.phone[1:]
        assert escaped != workers.phone and workers.phone.startswith("o")
        named = [await client.get(f"{workers.via}/api/{tail}", headers=bearer(workers.phone))
                 for tail in (f"x?token={workers.phone}", f"x?token={escaped}", workers.phone, escaped)]
    async with ws(workers.via, workers.phone) as page:
        await page.recv()
    assert [(answer.status_code, answer.json()) for answer in named] == [(403, {"error": "passage_not_served"})] * 4
    [request], [page] = workers.there.requests, workers.there.sockets
    for seen in (request, page):
        assert workers.phone not in str(vars(seen))
        headers = dict(seen.headers)
        assert headers["authorization"] == f"Bearer {workers.pairs['studio'][1]}"
        assert headers[REMOTE_HOP_HEADER] == "1"
    assert not {"cookie", "x-api-key", "x-copy", "x-forwarded-for", "origin", "x-mine"} & set(dict(request.headers))
    assert dict(request.headers)["x-openprogram-session-id"] == "s1"


@pytest.mark.anyio
async def test_only_the_owner_takes_the_passage(workers):
    every, _ = rbac.get_api_key_store().issue_key("ci", workspace_id="default", role="owner", scopes=("*",))
    auth = workers.here.auth
    cookie = {"Cookie": f"{auth.device_cookie_name}={workers.phone}", "Origin": workers.here.origin}
    async with http() as client:
        for path in ("/api/x", "/files/raw?path=a.bin"):
            # A computer that is paired and one that is not answer alike.
            for machine in ("studio", "nobody"):
                url = f"{workers.here.origin}/via/{machine}{path}"
                for headers in (bearer(every), cookie):
                    refused = await client.get(url, headers=headers)
                    assert (refused.status_code, refused.json()) == (403, {"error": "passage_owner_only"})
                assert (await client.get(url)).status_code == 401
        # The owner's own token is the owner's too.
        assert (await client.get(f"{workers.via}/api/x", headers=bearer(auth.token))).status_code == 200
    with pytest.raises(InvalidStatus) as refused:
        async with ws(workers.via, every):
            pass
    assert refused.value.response.status_code == 403
    assert len(workers.there.requests) == 1 and workers.there.sockets == []


@pytest.mark.anyio
@pytest.mark.parametrize("path", [
    "/api/auth/pairings", "/api/auth/devices", "/api/auth/keys", "/api/auth/pair", "/api/%61uth/pairings",
    "/api/remote-access", "/api/x/../auth/pairings", "/api/x/%2e%2e/auth/pairings"])
async def test_how_the_other_computer_signs_devices_in_is_not_reached(workers, path):
    # A raw connection: an HTTP library resolves the path before it sends it.
    reader, writer = await asyncio.open_connection("127.0.0.1", workers.here.port)
    writer.write(f"GET /via/studio{path} HTTP/1.1\r\nHost: 127.0.0.1:{workers.here.port}\r\n"
                 f"Authorization: Bearer {workers.phone}\r\nConnection: close\r\n\r\n".encode())
    answer = await reader.read()
    writer.close()
    assert answer.startswith(b"HTTP/1.1 403") and b"passage_not_served" in answer
    assert workers.there.requests == []


@pytest.mark.anyio
async def test_a_link_of_the_other_computer_is_shared_there(workers):
    # ``http_proxy`` keeps these here for a page that names no computer; a passage names one.
    paths = ("/api/shares", "/api/shares/s1/update")
    async with http() as client:
        for path in paths:
            assert (await client.get(workers.via + path, headers=bearer(workers.phone))).status_code == 200
    assert [request.path for request in workers.there.requests] == list(paths)


# ---- one step ------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_second_step_is_refused_on_both_sides(workers):
    async with http() as client:
        for path in ("/via/beyond/api/x", "/%76ia/beyond/api/x", "/via"):
            refused = await client.get(workers.via + path, headers=bearer(workers.phone))
            assert (refused.status_code, refused.json()) == (403, {"error": "passage_one_step"})
        # What arrives through a passage does not enter the next one.
        arrived = bearer(workers.there.device(), **{REMOTE_HOP_HEADER: "1"})
        refused = await client.get(f"{workers.there.origin}/via/beyond/api/x", headers=arrived)
        assert (refused.status_code, refused.json()) == (403, {"error": "passage_one_step"})
    with pytest.raises(InvalidStatus) as refused:
        async with ws(f"{workers.there.origin}/via/beyond", workers.there.device(), **{REMOTE_HOP_HEADER: "1"}):
            pass
    assert refused.value.response.status_code == 403
    assert workers.beyond.requests == workers.beyond.sockets == workers.there.requests == []


@pytest.mark.anyio
async def test_an_action_that_came_through_a_passage_is_not_forwarded_further(monkeypatch):
    async def sent(*_args):
        raise AssertionError("it went on to a third computer")

    monkeypatch.setattr(forward.Upstream, "send", sent)
    monkeypatch.setattr(forward, "_is_local", lambda _sid: False)
    monkeypatch.setattr(links, "_projects_changed", lambda: None)
    links._store("beyond", "sessions", [{"id": "s-beyond", "title": "x"}])
    owner = {"authority": {"speaker_kind": "owner", "authority_tier": "owner"}}
    page = SimpleNamespace(scope={"state": owner, "headers": [(REMOTE_HOP_HEADER.encode(), b"1")]})
    try:
        assert await forward.forward(page, {"action": "load_session", "session_id": "s-beyond"}) is False
        # A send would start a conversation here under the other one's id.
        assert await forward.refusal(page, {"action": "chat", "session_id": "s-beyond"})
        assert await forward.refusal(page, {"action": "chat", "session_id": "s-new"}) is None
    finally:
        links._forget("beyond")
        links._seen_owner.clear()


# ---- both sides end together ------------------------------------------------------


@pytest.mark.anyio
async def test_a_client_that_leaves_ends_its_connection_there(workers):
    async with ws(workers.via, workers.phone) as page:
        await page.recv()
        await page.close(4007)
    await until(lambda: workers.there.sockets[0].code is not None)
    assert workers.there.sockets[0].code == 4007
    assert passage._open == {}


@pytest.mark.anyio
@pytest.mark.parametrize("code, told", [(1000, 1000), (4300, 4300), (4401, passage.REVOKED_THERE)])
async def test_a_connection_closed_there_is_closed_here(workers, code, told):
    """4401 says that a device was revoked: there it is this computer, not the client."""
    async with ws(workers.via, workers.phone) as page:
        await page.recv()
        await page.send(f"close {code}")
        with pytest.raises(ConnectionClosed):
            await page.recv()
        assert page.close_code == told
    await until(lambda: not passage._open)


@pytest.mark.anyio
async def test_a_client_that_leaves_ends_its_request_there(workers):
    async with http() as client, client.stream(
            "GET", f"{workers.via}/api/slow", headers=bearer(workers.phone)) as answer:
        async for _chunk in answer.aiter_raw():
            break
    await asyncio.wait_for(workers.there.cut.wait(), 5)
    await until(lambda: not passage._open)


@pytest.mark.anyio
async def test_revoking_the_client_here_ends_its_connection_there(workers):
    async with ws(workers.via, workers.phone) as page:
        await page.recv()
        workers.here.auth.devices.revoke(workers.phone.split(".")[1])
        with pytest.raises(ConnectionClosed):
            await page.recv()
        assert page.close_code == 4401
    await until(lambda: workers.there.sockets[0].code is not None)


@pytest.mark.anyio
async def test_revoking_the_client_here_ends_its_request_there(workers):
    async with http() as client, client.stream(
            "GET", f"{workers.via}/api/slow", headers=bearer(workers.phone)) as answer:
        with pytest.raises(httpx.RemoteProtocolError):  # Cut short, not ended.
            async for _chunk in answer.aiter_raw():
                workers.here.auth.devices.revoke(workers.phone.split(".")[1])
    await asyncio.wait_for(workers.there.cut.wait(), 5)
    await until(lambda: not passage._open)


@pytest.mark.anyio
async def test_a_request_ends_when_the_other_computer_revokes_this_one(workers):
    async with http() as client, client.stream(
            "GET", f"{workers.via}/api/slow", headers=bearer(workers.phone)) as answer:
        with pytest.raises(httpx.RemoteProtocolError):
            async for _chunk in answer.aiter_raw():
                workers.there.auth.devices.revoke(workers.pairs["studio"][1].split(".")[1])
    await asyncio.wait_for(workers.there.cut.wait(), 5)
    await until(lambda: not passage._open)


@pytest.mark.anyio
@pytest.mark.parametrize("who", ["owner", "device"])
async def test_a_handler_that_asks_whether_the_client_is_there_is_told(workers, who):
    token = workers.there.auth.token if who == "owner" else workers.there.device()
    async with http() as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get(f"{workers.there.origin}/api/polled?silent=1", headers=bearer(token), timeout=0.2)
    await asyncio.wait_for(workers.there.cut.wait(), 5)


@pytest.mark.anyio
async def test_a_devices_requests_leave_no_task_behind(workers):
    lost: list[str] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: lost.append(context["message"]))
    device = bearer(workers.there.device())
    async with http() as client:
        async with client.stream("GET", f"{workers.there.origin}/api/polled", headers=device) as answer:
            begun, most, parts = 0, 0, 0
            async for _part in answer.aiter_raw():
                parts += 1
                most = max(most, len(asyncio.all_tasks()))
                begun = begun or most
                if parts == 40:
                    break
        assert most < begun + 5
        for _ in range(5):
            assert (await client.get(f"{workers.via}/api/x", headers=bearer(workers.phone))).status_code == 200
    await asyncio.sleep(0.1)
    gc.collect()  # A task that waits for ever says so as it goes.
    await asyncio.sleep(0)
    assert lost == []


def test_a_computer_removed_by_the_command_line_is_let_go(monkeypatch):
    """Another process edits the machines: the Worker hears of it from the file."""
    from openprogram.interfaces.server.server import register_server_reload_hooks
    from openprogram.interfaces.server.websocket_actions import machines
    from openprogram.operations.worker.config_reloader import ConfigReloader

    told = []
    monkeypatch.setattr(machines, "_machines_changed", lambda: told.append(1))
    read = {"machines": {"items": [{"id": "studio"}]}}
    reloader = ConfigReloader(reader=lambda: read)
    register_server_reload_hooks(reloader)
    reloader.reload()
    told.clear()
    read = {"machines": {"items": [{"id": "studio"}]}, "theme": "x"}
    reloader.reload()
    assert told == []
    read = {"machines": {"items": []}, "theme": "x"}
    reloader.reload()
    assert told == [1]


@pytest.mark.anyio
async def test_a_computer_removed_here_is_let_go(workers, monkeypatch):
    kept = {name: asyncio.create_task(asyncio.sleep(60)) for name in ("studio", "beyond")}
    monkeypatch.setattr(links, "_stop", asyncio.Event())
    monkeypatch.setattr(links, "_tasks", dict(kept))
    monkeypatch.setattr(links, "_wakeups", {name: asyncio.Event() for name in kept})
    async with ws(workers.via, workers.phone) as page:
        await page.recv()
        links._sync_on_loop({"studio", "beyond"})  # A machine edited, none removed.
        await page.send("still open")
        assert await page.recv() == "still open"
        links._sync_on_loop({"beyond"})
        with pytest.raises(ConnectionClosed):
            await page.recv()
    kept["beyond"].cancel()
    await until(lambda: workers.there.sockets[0].code is not None)


# ---- a computer that does not answer --------------------------------------------


@pytest.mark.anyio
async def test_what_is_wrong_there_is_not_said_of_the_client(workers):
    async def refused(machine: str) -> tuple:
        async with http() as client:
            answer = await client.get(f"{workers.here.origin}/via/{machine}/api/x", headers=bearer(workers.phone))
        with pytest.raises(InvalidStatus) as closed:
            async with ws(f"{workers.here.origin}/via/{machine}", workers.phone):
                pass
        assert closed.value.response.status_code == answer.status_code
        return answer.status_code, answer.json()["error"]

    assert await refused("nobody") == (404, "machine_unknown")
    routes, token = workers.pairs["studio"]
    workers.there.auth.devices.revoke(token.split(".")[1])
    assert await refused("studio") == (424, "machine_revoked")
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))  # An address nobody listens on.
    away = f"http://127.0.0.1:{taken.getsockname()[1]}"
    workers.pairs["studio"] = ([away], token)
    assert await refused("studio") == (503, "machine_unreachable")
    # The next address of the same computer takes the request, once.
    workers.pairs["studio"] = ([away, *routes], workers.there.device())
    async with http() as client:
        answer = await client.post(f"{workers.via}/api/x", content=b"once", headers=bearer(workers.phone))
    taken.close()
    assert answer.json()["bytes"] == 4 and len(workers.there.requests) == 1


# ---- what it costs --------------------------------------------------------------


@pytest.mark.anyio
async def test_twenty_pictures_take_one_connection_and_little_time(workers, monkeypatch):
    opened: list = []
    real = httpx.AsyncClient

    class Counted(real):
        def __init__(self, **options):
            opened.append(options)
            super().__init__(**options)

    monkeypatch.setattr(httpx, "AsyncClient", Counted)
    monkeypatch.setattr(passage, "IDLE_SECONDS", 0.2)
    async with http() as client:
        opened.clear()
        started = time.process_time()
        for _ in range(20):
            answer = await client.get(f"{workers.via}/files/raw?path=b.png", headers=bearer(workers.phone))
            assert answer.content == PICTURE
        # 4 MB through client, passage and stand-in, all in this process.
        assert time.process_time() - started < 1.5
    assert len(opened) == 1
    await until(lambda: not passage._clients)


# ---- the Worker's own application ------------------------------------------------


@pytest.mark.anyio
async def test_the_worker_serves_it_for_the_computers_paired_here(tmp_path, monkeypatch):
    import os

    from openprogram.host import machines
    from openprogram.interfaces.server.handshake import server_identity
    from openprogram.interfaces.server.server import create_app

    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    os.chmod(config, 0o600)
    for name in ("openprogram.state.paths.get_config_path", "openprogram.state.user.config.get_config_path"):
        monkeypatch.setattr(name, lambda: config)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda _machine_id: None)
    there = Worker("there")
    await there.start()
    auth = OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1", port=18100, allowed_origins=())
    app = create_app(owner_auth=auth)
    assert "machine_passage" in server_identity()["capabilities"]
    machine = machines.save_machine({"name": "Studio", "connection": {
        "kind": "openprogram", "url": there.origin, "token": there.device(), "device_id": "0" * 16}})
    machines.save_machine({"name": "Box", "connection": {"kind": "ssh", "target": "me@box.invalid"}})
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18100",
                                     headers=bearer(auth.token)) as client:
            answer = await client.get(f"/via/{machine.id}/api/agents")
            assert (answer.status_code, answer.json()["at"]) == (200, "there")
            for unknown in ("box", "local", "nobody"):
                refused = await client.get(f"/via/{unknown}/api/agents")
                assert (refused.status_code, refused.json()) == (404, {"error": "machine_unknown"})
            machines.set_enabled(machine.id, False)
            assert (await client.get(f"/via/{machine.id}/api/agents")).status_code == 404
    finally:
        await there.stop()
