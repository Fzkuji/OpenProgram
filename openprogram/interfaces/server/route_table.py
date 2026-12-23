"""Paths without parameters are looked up before the router compares them with every route.

The Worker has about 600 routes, and Starlette's router compares each request
with them one after another, on the event loop: about 0.8 ms and 13,000 calls
for a path that is registered late. :class:`RouteTable` stands in front of
that comparison. For a path that some route is registered with literally it
keeps the few routes that can match it, in their registered order, and gives
the request to a router of only those. The library's own matching therefore
still decides between them: the first match, the answer to HEAD and the 405.
Every other path goes to the unchanged router.

Whether a route matches a path at all does not depend on the method, so one
entry serves every method.
"""
from __future__ import annotations

import asyncio
from operator import eq
from typing import Any, Iterator

from starlette.routing import BaseRoute, Mount, Route, Router, WebSocketRoute

#: (literal paths, literal beginnings of paths with parameters) of one route.
_Paths = tuple[frozenset[str], tuple[str, ...]]


class _Unknown(Exception):
    """A kind of route whose paths cannot be read: it is compared with every request."""


def _included(route: BaseRoute) -> tuple[str, list[BaseRoute]] | None:
    """The prefix and routes of a router FastAPI included, which it keeps as one route."""
    router = getattr(route, "original_router", None)
    if router is None:
        return None
    prefix = getattr(getattr(route, "include_context", None), "prefix", None)
    if not isinstance(prefix, str):
        raise _Unknown
    return prefix, router.routes


def _patterns(route: BaseRoute, prefix: str = "") -> Iterator[tuple[str, bool]]:
    """(path up to its first parameter, whether it goes on after that) for each HTTP path of a route."""
    if isinstance(route, WebSocketRoute):
        return
    if isinstance(route, (Route, Mount)):
        literal, brace, _ = (prefix + route.path).partition("{")
        yield literal, bool(brace) or isinstance(route, Mount)
        return
    included = _included(route)
    if included is None:
        raise _Unknown
    for inner in included[1]:
        yield from _patterns(inner, prefix + included[0])


def _paths(route: BaseRoute) -> _Paths | None:
    try:
        found = list(_patterns(route))
    except _Unknown:
        return None
    return (frozenset(path for path, open_ended in found if not open_ended),
            tuple({path for path, open_ended in found if open_ended}))


def _route_lists(routes: list[BaseRoute]) -> Iterator[list[BaseRoute]]:
    """``routes`` and the route list of every router included in it."""
    yield routes
    for route in routes:
        router = getattr(route, "original_router", None)
        if router is not None:
            yield from _route_lists(router.routes)


class RouteTable:
    """An ASGI application in front of a router's own matching."""

    def __init__(self, router: Router) -> None:
        self._router = router
        self._scan = router.middleware_stack
        self._lists: list[list[BaseRoute]] = []
        self._seen: list[list[BaseRoute]] = []
        self._routes: list[tuple[BaseRoute, _Paths | None]] = []
        self._literal: frozenset[str] = frozenset()
        self._exact: dict[str, Router] = {}
        self._included_read = False

    def _read(self) -> None:
        self._lists = list(_route_lists(self._router.routes))
        self._seen = [list(routes) for routes in self._lists]
        self._routes = [(route, _paths(route)) for route in self._router.routes]
        self._literal = frozenset().union(*(paths[0] for _, paths in self._routes if paths is not None))
        self._exact = {}

    def _read_included(self) -> None:
        """Have FastAPI work out every route of the included routers, which it keeps afterwards."""
        from fastapi.routing import iter_route_contexts

        for _ in iter_route_contexts(self._router.routes):
            pass
        self._included_read = True

    def exact(self, path: str) -> Router | None:
        """The router for a path that is registered literally, else None."""
        # Routes are added and moved in plain lists, by Programs and MCP
        # mounts after creation too. Comparing the lists with the copies read
        # last compares identities in C: 2 microseconds for 1,000 routes.
        if not self._lists or not all(map(eq, self._lists, self._seen)):
            self._read()
        found = self._exact.get(path)
        if found is None and path in self._literal:
            found = self._exact[path] = Router(
                [route for route, paths in self._routes
                 if paths is None or path in paths[0] or path.startswith(paths[1])],
                redirect_slashes=False, default=self._scan)
        return found

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("root_path"):
            await self._scan(scope, receive, send)
            return
        found = self.exact(scope["path"])
        if not self._included_read and (found is None or any(map(_included, found.routes))):
            # FastAPI does this at the first comparison with an included
            # router, about 130 ms of work that must not hold the event loop.
            await asyncio.to_thread(self._read_included)
        if found is None:
            await self._scan(scope, receive, send)
            return
        # A handler that asks for its router gets the one with all routes.
        scope.setdefault("router", self._router)
        await found(scope, receive, send)


def install(app: Any) -> RouteTable:
    """Put a table in front of ``app``'s router, inside its middleware and error handling."""
    table = app.router.middleware_stack = RouteTable(app.router)
    return table


__all__ = ["RouteTable", "install"]
