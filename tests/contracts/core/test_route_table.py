"""The exact table in front of the router chooses what comparing every route would choose."""
from __future__ import annotations

import asyncio
import sys
import threading

import pytest
from starlette.responses import PlainTextResponse
from starlette.routing import Match, Mount, Route

from openprogram.interfaces.server import frontend
from openprogram.interfaces.server.owner_auth import OwnerAuthState
from openprogram.interfaces.server.route_table import RouteTable, _patterns, _included
from openprogram.interfaces.server.server import create_app

#: Python and C calls of one request through every layer, counted by the profiler: independent of load.
CALLS = 1_500
HOST = "127.0.0.1:18100"


@pytest.fixture(scope="module")
def state():
    return OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1", port=18100, allowed_origins=())


@pytest.fixture(scope="module")
def export(tmp_path_factory):
    out = tmp_path_factory.mktemp("export")
    chunks = out / "_next" / "static" / "chunks"
    chunks.mkdir(parents=True)
    (chunks / "app.js").write_text("run()\n" * 200, encoding="utf-8")
    for page in ("index.html", "chat.html"):
        (out / page).write_text("<html></html>", encoding="utf-8")
    return out


@pytest.fixture(scope="module")
def app(state, export):
    patch = pytest.MonkeyPatch()
    patch.setattr(frontend, "out_dir", lambda: export)
    yield create_app(owner_auth=state)
    patch.undo()


@pytest.fixture
def table(app) -> RouteTable:
    return app.router.middleware_stack


def _scope(path: str, method: str = "GET", headers: tuple = ()) -> dict:
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
            "raw_path": path.encode(), "query_string": b"", "root_path": "", "scheme": "http",
            "headers": [(b"host", HOST.encode()), *headers], "client": ("127.0.0.1", 5000),
            "server": ("127.0.0.1", 18100)}


def _request(app, path: str, method: str = "GET", *, token: str | None = None, headers: tuple = (),
             count: bool = False):
    """(status, headers, body, calls) of one request through the whole application."""
    sent, calls = [], 0

    def note(_frame, event, _argument) -> None:
        nonlocal calls
        calls += event in ("call", "c_call")

    async def send(message) -> None:
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def run() -> None:
        scope = _scope(path, method, headers + (((b"authorization", f"Bearer {token}".encode()),) if token else ()))
        if count:
            sys.setprofile(note)
        try:
            await app(scope, receive, send)
        finally:
            if count:
                sys.setprofile(None)

    asyncio.run(run())
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body, calls


def _chosen(routes, scope):
    """(route, how it matches) by the router's rule: the first full match, else the first partial one."""
    partial = None
    for route in routes:
        match, _ = route.matches(dict(scope))
        if match is Match.FULL:
            return route, match
        if match is Match.PARTIAL and partial is None:
            partial = route, match
    return partial


def _flat(routes):
    for route in routes:
        included = _included(route)
        if included is None:
            yield route
        else:
            yield from _flat(included[1])


def test_the_table_chooses_what_the_router_chooses(app, table):
    """Every literal path, with each of its methods, HEAD, and one no route takes."""
    methods: dict[str, set[str]] = {}
    for route in _flat(app.router.routes):
        for literal, open_ended in _patterns(route) if isinstance(route, Route) else ():
            if not open_ended:
                methods.setdefault(literal, {"HEAD", "TRACE"}).update(route.methods or ())
    assert len(methods) > 300
    wrong = []
    for path, asked in sorted(methods.items()):
        found = table.exact(path)
        assert found is not None, path
        for method in sorted(asked):
            scope = _scope(path, method)
            if _chosen(found.routes, scope) != _chosen(app.router.routes, scope):
                wrong.append((path, method))
    assert not wrong


@pytest.mark.parametrize("path", ["/healthz", "/_next/static/chunks/app.js"])
def test_an_early_answer_costs_few_calls(app, state, path):
    """Comparing about 600 routes took 13,000 calls."""
    _request(app, path, token=state.token)
    status, _, _, calls = _request(app, path, token=state.token, count=True)
    assert status == 200
    assert calls <= CALLS


def test_head_and_a_refused_method_are_answered_as_by_the_router(app, table, state):
    answers = {}
    for stack in (table, table._scan):
        app.router.middleware_stack = stack
        try:
            answers[stack] = [
                (status, {name.lower() for name in (headers.get(b"allow") or b"").decode().split(", ")}, body)
                for path, method in (("/healthz", "HEAD"), ("/healthz", "DELETE"), ("/api/settings", "HEAD"),
                                     ("/api/settings", "TRACE"), ("/api/folder-trust", "TRACE"))
                for status, headers, body, _ in [_request(app, path, method, token=state.token)]
            ]
        finally:
            app.router.middleware_stack = table
    assert answers[table] == answers[table._scan]
    assert 405 in [status for status, _, _ in answers[table]]


def test_a_route_added_later_is_found_by_the_next_request(app, table, state):
    path = "/added/after-creation"
    assert _request(app, path, token=state.token)[2] != b"added"
    assert table.exact(path) is None
    routes = app.router.routes

    async def added(_request):
        return PlainTextResponse("added")

    before = list(routes)
    try:
        app.add_route(path, added)
        assert table.exact(path) is not None
        # The page fallback was registered before it, so it still comes first.
        assert _request(app, path, token=state.token)[2] != b"added"
        routes.insert(0, routes.pop())
        assert _request(app, path, token=state.token)[2] == b"added"
    finally:
        routes[:] = before
    assert table.exact(path) is None


def test_a_route_added_to_an_included_router_is_found(app, table, state):
    router = next(route.original_router for route in app.router.routes if _included(route))
    before = list(router.routes)

    @router.get("/added/to-an-included-router")
    async def added():
        return {"added": True}

    path = router.routes[-1].path  # with the router's own prefix
    try:
        assert table.exact(path) is not None
        assert _request(app, path, token=state.token)[2] == b'{"added":true}'
    finally:
        router.routes[:] = before


def test_a_mount_and_an_unknown_kind_of_route_keep_their_place():
    from starlette.routing import Host, Router

    async def answer(text, scope, receive, send):
        await PlainTextResponse(text)(scope, receive, send)

    def endpoint(text):
        async def run(_request):
            return PlainTextResponse(text)
        return run

    router = Router([
        Host("other.example", app=PlainTextResponse("host")),
        Mount("/files", app=PlainTextResponse("mount")),
        Route("/files/list", endpoint("route")),
        Route("/{name}/one", endpoint("parameter")),
        Route("/items/one", endpoint("literal")),
    ])
    table = RouteTable(router)
    first = {path: _chosen(table.exact(path).routes, _scope(path))[0] for path in ("/files/list", "/items/one")}
    assert first == {"/files/list": router.routes[1], "/items/one": router.routes[3]}
    for path in first:
        assert table.exact(path).routes[0] is router.routes[0]
    assert table.exact("/items/two") is None


def test_the_included_routers_are_read_off_the_loop(state, monkeypatch):
    """FastAPI works their routes out at the first comparison: 130 ms, on whichever thread compares."""
    from fastapi import routing

    app, readers = create_app(owner_auth=state), []
    built = routing._IncludedRouter._build_effective_context

    def note(self, route):
        readers.append(threading.current_thread())
        return built(self, route)

    monkeypatch.setattr(routing._IncludedRouter, "_build_effective_context", note)
    assert _request(app, "/healthz")[0] == 200
    assert readers == []
    _request(app, "/api/sessions/none/anything", token=state.token)
    assert len(readers) > 100 and threading.main_thread() not in readers


def test_a_page_file_still_passes_the_owner_check(app):
    """The page files are public to every address this server answers, and to no other."""
    path = "/_next/static/chunks/app.js"
    assert _request(app, path)[0] == 200
    for headers in ([(b"host", b"attacker.example")],
                    [(b"host", HOST.encode()), (b"origin", b"https://attacker.example")],
                    [(b"host", HOST.encode()), (b"sec-fetch-site", b"cross-site")]):
        sent = []

        async def send(message):
            sent.append(message)

        asyncio.run(app({**_scope(path), "headers": headers}, None, send))
        assert sent[0]["status"] == 403, headers


def test_a_page_file_can_name_nothing_outside_its_folder(app, export):
    (export.parent / "secret.txt").write_text("secret", encoding="utf-8")
    for path in ("/_next/static/../../../secret.txt", "/_next/static/%2e%2e/../../../secret.txt", "/_next/static//etc/passwd"):
        status, _, body, _ = _request(app, path)
        assert b"secret" not in body and b"root:" not in body
        assert status in (200, 404)
    # Anything a page file's address does not start with needs the credential.
    for path in ("/_next/../api/settings", "/_next/static", "//_next/static/chunks/app.js"):
        assert _request(app, path)[0] != 200 or b"run()" not in _request(app, path)[2]
    assert _request(app, "/api/settings")[0] == 401
