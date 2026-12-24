"""What somebody with a shared link reaches, and all they reach.

An ASGI application of its own, not a route of the Worker's: it has no owner
API, reads no cookie and sets none, and answers only from the copy a link has
(``openprogram/operations/sharing``). ``share_listener.py`` runs it on this
computer's addresses while there is a link; for the Tailscale built into
OpenProgram, ``owner_auth.py`` hands it the requests the sidecar marks as coming
from the owner's tailnet.

  GET /share/<token>/                        the page of the link
  GET /share/<token>/<path>                  a file of it
  POST /share/<token>/_password              password=…, answered with the address below
  GET /share/<token>/_g/<grant>/[<path>]     the same for a visitor who gave the password

Everything else, a link that ended and one that never was, is the same page
with status 404. A page of a project runs its scripts in a sandbox without an
origin, so it can reach neither this computer's OpenProgram nor another link.
"""
from __future__ import annotations

import asyncio
import html
import mimetypes
import re
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote

from starlette.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from openprogram.host._platform.filesystem import renamed_by_windows
from openprogram.operations.sharing import reach, records

GRANTED, PASSWORD = "_g", "_password"
_MAX_FORM = 4096
#: Wrong passwords a visitor, and everybody together, may give one link within a time.
_WINDOW_SECONDS, _VISITOR_TRIES, _ALL_TRIES = 600.0, 8, 100
_MAX_WATCHED = 1000

_HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow"}
_FORM_POLICY = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; "
                "frame-ancestors 'none'")
_CONVERSATION_POLICY = ("default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; "
                        "form-action 'none'; base-uri 'none'; frame-ancestors 'none'; "
                        "sandbox allow-popups allow-popups-to-escape-sandbox allow-downloads")
_PAGE_POLICY = ("sandbox allow-scripts allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox "
                "allow-downloads allow-pointer-lock")

# Windows takes the types of files from its registry, where another program may have changed them.
_TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".map": "application/json; charset=utf-8", ".wasm": "application/wasm",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon", ".pdf": "application/pdf",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav",
}
_PLAIN = frozenset({".txt", ".md", ".csv", ".log", ".py", ".sh", ".toml", ".yaml", ".yml", ".ini", ".xml", ".ts", ".tsx",
                    ".jsx", ".sql", ".tex", ".c", ".cpp", ".h", ".rs", ".go", ".java", ".rb"})

_WORDS = {
    "en": {
        "lang": "en", "gone": "This link does not open",
        "gone_more": "It has ended, or the address is not complete. Ask the person who sent it for a new one.",
        "title": "Password", "ask": "This link has a password. The person who sent it can tell you.",
        "label": "Password", "open": "Open", "wrong": "That is not the password.",
        "wait": "Too many wrong passwords. Try again in ten minutes.",
    },
    "zh": {
        "lang": "zh-CN", "gone": "这个链接打不开", "gone_more": "链接已经结束，或者地址不完整。请向发送者要一个新的链接。",
        "title": "密码", "ask": "这个链接设有密码，请向发送者询问。", "label": "密码", "open": "打开",
        "wrong": "密码不正确。", "wait": "密码错误次数过多，请十分钟后再试。",
    },
}
_STYLE = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1a1a1a;--muted:#6b7280;--border:#d1d5db;--accent:#2563eb;--error:#b91c1c}
@media(prefers-color-scheme:dark){:root{--bg:#16181d;--fg:#e6e6e6;--muted:#9aa0aa;--border:#3a3f49;--accent:#3b6fd8;--error:#f87171}}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif}
main{width:min(22rem,calc(100vw - 2.5rem))}h1{font-size:1.25rem;margin:0 0 .5rem}p{margin:0 0 1rem;color:var(--muted)}
label{display:block;font-size:.875rem;margin-bottom:.35rem}.error{color:var(--error)}
input,button{box-sizing:border-box;width:100%;font:inherit;padding:.6rem .75rem;border-radius:.5rem;border:1px solid var(--border)}
input{background:var(--bg);color:var(--fg);margin-bottom:.75rem}button{background:var(--accent);border-color:var(--accent);color:#fff;cursor:pointer}
"""

#: (link, visitor) -> when wrong passwords were given; under ("link", "") those of everybody.
_tries: dict[tuple[str, str], deque[float]] = {}


class ShareApp:
    """The application for one way in: ``lan``, ``tailnet`` (an address of this computer) or ``builtin``."""

    def __init__(self, way: str) -> None:
        self.way = way

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            await (await self._answer(scope, receive))(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})

    async def _answer(self, scope: Any, receive: Any) -> Response:
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers") or ()}
        say = _WORDS["zh" if headers.get("accept-language", "").lower().startswith("zh") else "en"]
        method, path = scope["method"], str(scope.get("path") or "")
        visitor = self._visitor(scope, headers)
        if not visitor or method not in ("GET", "HEAD", "POST") or not path.startswith(records.PREFIX):
            return _gone(say)
        token, slash, rest = path[len(records.PREFIX):].partition("/")
        share = await asyncio.to_thread(records.by_token, token)
        if share is None or not self._serves(share):
            return _gone(say)
        base = share.path()
        if method == "POST":
            if share.password is None or rest != PASSWORD:
                return _gone(say)
            return await self._password(share, visitor, receive, say)
        if not slash:
            return _to(base)
        first, _, inside = rest.partition("/")
        if first == GRANTED:
            grant, slash, rest = inside.partition("/")
            if share.password is None or not records.granted(share, visitor, grant):
                return _to(base)
            if not slash:
                return _to(f"{base}{GRANTED}/{grant}/")
            base = f"{base}{GRANTED}/{grant}/"
        elif share.password is not None:
            return _form(base, say)
        if not rest and "/" in share.entry:
            # The files a page names are found from its own place in the copy.
            return _to(base + quote(share.entry))
        wanted = rest or share.entry
        found = await asyncio.to_thread(_file, share, wanted)
        if found is None:
            return _gone(say)
        if method == "GET" and wanted == share.entry and _is_view(headers):
            await asyncio.to_thread(records.viewed, share.id)
        return _file_response(share, found, wanted == share.entry)

    def _visitor(self, scope: Any, headers: dict[str, str]) -> str:
        """The network address a request came from, or ``""`` when it is not of the network this way is for."""
        address = str((scope.get("client") or ("",))[0])
        if self.way == "builtin":
            return headers.get("x-forwarded-for", "").rpartition(",")[2].strip() or address
        near = reach.in_lan(address) if self.way == reach.LAN else reach.in_tailnet(address)
        return address if near else ""

    def _serves(self, share: records.Share) -> bool:
        return (reach.LAN if self.way == reach.LAN else reach.TAILNET) in share.ways

    async def _password(self, share: records.Share, visitor: str, receive: Any, say: dict[str, str]) -> Response:
        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return _gone(say)
            body += message.get("body", b"")
            if len(body) > _MAX_FORM:
                return _form(share.path(), say, say["wrong"], 403)
            if not message.get("more_body"):
                break
        if not _may_try(share.id, visitor):
            return _form(share.path(), say, say["wait"], 429)
        given = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).get("password", [""])[0]
        if not await asyncio.to_thread(records.password_matches, share, given):
            return _form(share.path(), say, say["wrong"], 403)
        _tries.pop((share.id, visitor), None)
        return _to(f"{share.path()}{GRANTED}/{records.grant(share, visitor)}/")


def _may_try(share_id: str, visitor: str) -> bool:
    """Count one try. The right password forgets the visitor's own."""
    now = time.monotonic()
    if len(_tries) > _MAX_WATCHED:
        for key in [key for key, held in _tries.items() if not held or now - held[-1] > _WINDOW_SECONDS]:
            del _tries[key]
    held = [(_tries.setdefault((share_id, visitor), deque()), _VISITOR_TRIES),
            (_tries.setdefault((share_id, ""), deque()), _ALL_TRIES)]
    for times, _ in held:
        while times and now - times[0] > _WINDOW_SECONDS:
            times.popleft()
    if any(len(times) >= limit for times, limit in held):
        return False
    for times, _ in held:
        times.append(now)
    return True


def _is_view(headers: dict[str, str]) -> bool:
    """Whether somebody opened the page: not a browser reading it ahead, nor going on with a part of it."""
    return ("prefetch" not in headers.get("sec-purpose", headers.get("purpose", "")) and "range" not in headers
            and headers.get("sec-fetch-dest", "document") in ("document", "iframe", "empty"))


def _file(share: records.Share, wanted: str) -> Path | None:
    """A file of the link's copy, by its address. The server has decoded that once, which is enough."""
    parts = wanted.split("/")
    if parts[-1] == "":
        parts[-1] = "index.html"
    if any(part in ("", ".", "..") or re.search(r'[\\:\0]', part) for part in parts):
        return None
    target = records.folder().joinpath(share.id, share.copy, *parts)
    if renamed_by_windows(str(target)):
        return None
    try:
        return target if target.is_file() else None
    except OSError:
        return None


def _file_response(share: records.Share, path: Path, entry: bool) -> Response:
    suffix = path.suffix.lower()
    # The copy of a page asks for its own files without an origin, which only this lets it read.
    headers = {**_HEADERS, "Access-Control-Allow-Origin": "*", "Cross-Origin-Resource-Policy": "cross-origin"}
    kind = _TYPES.get(suffix) or ("text/plain; charset=utf-8" if suffix in _PLAIN else mimetypes.guess_type(path.name)[0] or "")
    if share.kind == records.CONVERSATION and entry:
        headers["Content-Security-Policy"] = _CONVERSATION_POLICY
    elif suffix in (".html", ".htm"):
        headers["Content-Security-Policy"] = _PAGE_POLICY
    elif suffix != ".pdf":  # a browser shows no PDF in a sandbox
        headers["Content-Security-Policy"] = "sandbox"
    if share.kind == records.PAGE or kind.startswith(("image/", "video/", "audio/", "text/")) or suffix == ".pdf":
        return FileResponse(path, media_type=kind or "application/octet-stream", headers=headers)
    return FileResponse(path, media_type=kind or "application/octet-stream", filename=path.name, headers=headers)


def _to(address: str) -> Response:
    return RedirectResponse(address, status_code=303, headers=_HEADERS)


def _shell(say: dict[str, str], title: str, body: str, status: int) -> Response:
    page = (f'<!DOCTYPE html><html lang="{say["lang"]}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">'
            f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head><body><main>{body}</main></body></html>")
    return HTMLResponse(page, status_code=status, headers={**_HEADERS, "Content-Security-Policy": _FORM_POLICY})


def _gone(say: dict[str, str]) -> Response:
    return _shell(say, say["gone"], f"<h1>{say['gone']}</h1><p>{say['gone_more']}</p>", 404)


def _form(base: str, say: dict[str, str], problem: str = "", status: int = 401) -> Response:
    """The password page. It names neither the link's title nor who made it."""
    note = f'<p class="error" role="alert">{problem}</p>' if problem else ""
    return _shell(say, say["title"], (
        f'<h1>{say["title"]}</h1><p>{say["ask"]}</p>{note}<form method="post" action="{base}{PASSWORD}">'
        f'<label for="password">{say["label"]}</label><input id="password" name="password" type="password" required '
        f'autofocus autocomplete="off"><button type="submit">{say["open"]}</button></form>'), status)


_builtin = ShareApp("builtin")


def tailnet_request(scope: Any, headers: dict[str, list[str]]) -> ShareApp | None:
    """The application for a request of the Worker's own listener, when it is for a link and from the owner's tailnet."""
    if scope.get("type") != "http" or not str(scope.get("path") or "").startswith(records.PREFIX):
        return None
    from openprogram.host.security import remote_access

    marks = headers.get(remote_access.TAILNET_HEADER, [])
    return _builtin if len(marks) == 1 and remote_access.anywhere.from_tailnet(marks[0]) else None


__all__ = ["ShareApp", "tailnet_request"]
