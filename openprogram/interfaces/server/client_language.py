"""The language a client shows, so that the Worker's own sentences come in it.

An HTTP request tells it with its headers: the page keeps the language chosen
there in the cookie ``agentic_locale``, and every other client (the phone App,
the terminal interface, the command line) sends ``Accept-Language``. A
WebSocket says it when it connects, the same way, and again with ``language``
on any command, which holds for the connection from then on.

What answers the request runs under :func:`openprogram.host._platform.language.speaking`,
so ``tr(en, zh)`` picks the client's language there. A client that says nothing
is answered in English.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from openprogram.host._platform import language

COOKIE = "agentic_locale"

_COOKIE = re.compile(rb"(?:^|;\s*)" + COOKIE.encode() + rb"=(en|zh)(?:;|$)")


def accepted(value: str) -> str:
    """The one of the two languages an ``Accept-Language`` value asks for first, ``""`` for neither."""
    best, found = 0.0, ""
    for part in value.split(",")[:20]:
        name, _, weight = part.partition(";")
        code = language.code_of(name)
        if not code:
            continue
        try:
            share = float(weight.partition("=")[2]) if weight else 1.0
        except ValueError:
            share = 0.0
        if share > best:
            best, found = share, code
    return found


def of_headers(headers: Iterable[tuple[bytes, bytes]]) -> str:
    """The language a request's headers tell, ``""`` for none."""
    asked = ""
    for name, value in headers:
        lowered = name.lower()
        if lowered == b"cookie":
            chosen = _COOKIE.search(value)
            if chosen:
                return chosen[1].decode()
        elif lowered == b"accept-language" and not asked:
            asked = accepted(value.decode("latin-1"))
    return asked


class ClientLanguageMiddleware:
    """Answer each HTTP request in its client's language.

    The language is written into the request's ``Accept-Language`` as well: a
    request that is forwarded to another computer loses its cookies.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers") or ()
        chosen = of_headers(headers)
        if not chosen:
            await self.app(scope, receive, send)
            return
        kept = [(name, value) for name, value in headers if name.lower() != b"accept-language"]
        # In place: the middleware outside reads the route that is found from this same scope.
        scope["headers"] = [*kept, (b"accept-language", chosen.encode())]
        with language.speaking(chosen):
            await self.app(scope, receive, send)


def note(ws: Any, cmd: dict) -> None:
    """Keep the language a command names for the commands that follow on this connection.

    It is about the client, not part of the command: it is taken out, and
    ``remote_machines.forward`` says it again to another computer.
    """
    said = cmd.pop("language", None)
    if said in language.LANGUAGES:
        ws._reader_language = said


async def changed(ws: Any, cmd: dict) -> None:
    """``client_language``: a command that only names the language, for a page whose language is changed
    while it is connected. :func:`note` has kept it as it arrived."""


def of_socket(ws: Any) -> str:
    """The language of the connection's client, ``""`` when it has not told."""
    known = getattr(ws, "_reader_language", None)
    if known is None:
        scope = getattr(ws, "scope", None)
        known = of_headers(scope.get("headers") or ()) if isinstance(scope, dict) else ""
        try:
            ws._reader_language = known
        except AttributeError:
            pass  # A stand-in without attributes of its own: read again the next time.
    return known


__all__ = ["COOKIE", "ClientLanguageMiddleware", "accepted", "changed", "note", "of_headers", "of_socket"]
