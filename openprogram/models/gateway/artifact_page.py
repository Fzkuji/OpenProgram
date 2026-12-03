"""An artifact's page as a browser opens it, and its runtime's calls.

After yetone/magpie ``internal/gateway/artifacts_mcp.go`` (``artifactPage``,
``serveArtifact``, ``artifactShell``, ``artifactApp``, ``artifactPageCSP``,
``requestOrigin``, ``artifactType``), ``artifacts_api.go``
(``artifactAPIOpen``, ``artifactDB``, ``artifactEvents``,
``artifactRuntimeFor``), ``artifacts_self.go`` (``artifactPublish``,
``artifactFiles``, ``artifactChanged``, ``artifactMeta``,
``artifactLinked``), ``artifacts_assets.go`` (``artifactUpload``,
``artifactAssets``, ``artifactBlob``), ``artifacts_comments.go``
(``artifactComments``, ``artifactShellEvents``), ``artifacts_tts.go``,
``artifacts_dictation.go``, ``artifacts_pagemcp.go`` (``artifactMCP``,
``libraryServerOf``, ``pageToolOf``), ``artifacts_pagefiles.go``
(``artifactFiles``, ``filesPath``, ``filesList``, ``filesRevision``),
``chatpage.go`` (``plainOfMarkdown``), and ``internal/artifact/runtime.go``
(``PageRuntime``, ``SharedRuntime``, ``WithRuntime``), ``shell.go``
(``ShellPage``, ``ShellCSP``), ``app.go`` (``Manifest``, ``AppWorkerJS``,
``AppIconPNG``), ``store.go`` (``Served``, ``Whole``) (MIT License,
Copyright (c) yetone).

``/gateway/artifacts/<id>[@<n>]/`` is the page. A browser tab on this
computer gets the viewer's shell, which frames the page and draws its
comments, reads aloud, takes dictation and reaches MCP tools and the
project's files for it with its own token, out of the page's reach. The
frame, and every file of the page, is served in a sandbox of its own (an
opaque origin), with the page runtime (``window.claude``) and the page's
token in what a browser navigates to alone. ``<page>/_api/`` takes the
runtime's calls. Another computer, a paired device let in with its key,
reads the page alone, every capability null and no token in it. A page
the user shared is served to anyone with its link by ``artifact_share.py``,
its data, room and names with it, and its assets here, at their own address.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import math
import mimetypes
import os
import re
import secrets
import struct
import threading
import time
import zlib
from collections import deque
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator, Optional
from urllib.parse import quote, urlsplit

from . import artifact_assets as assets
from . import artifact_comments as comments
from . import artifact_store as store
from . import mcp_serve
from .mcp_artifacts import PAGE_PATH, _loopback_host, path_of, ref_of

API_DIR = "_api/"
#: What an artifact's page and files are served under (magpie ``artifactPageCSP``).
PAGE_CSP = ("sandbox allow-scripts allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox "
            "allow-downloads")
#: An asset's (magpie ``artifactBlob``); a PDF is shown by the browser's own viewer.
BLOB_CSP = "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; font-src 'self'; media-src 'self'"
API_BODY = 1 << 20
PUBLISH_BODY = store.MAX_VERSION * 4 // 3 + (1 << 20)
PUBLISH_MOST = 30
UPLOAD_MOST = 60
META_MOST = 200
TTS_MOST, TTS_TEXT = 60, 2000
DICTATION_MOST, DICTATION_AUDIO = 120, 8 << 20
MCP_MOST, MCP_INPUT, MCP_WAIT = 300, 1 << 20, 120.0
FILES_MOST, FILES_PAGE, FILES_READ, FILES_SAVED = 600, 500, 25 << 20, 512 << 20
POLL, BEAT = 2.0, 25.0
APP_MANIFEST, APP_WORKER, APP_ICON = "app.webmanifest", "app-sw.js", "app-icon-"
APP_ICON_SIZES = (192, 512)
VOICES = ("buttery", "airy", "glassy", "rounded")
AUDIO_TYPES = ("audio/webm", "audio/ogg", "audio/mp4", "audio/wav")
REFUSED_SAVES = {".exe", ".js", ".mjs", ".cjs", ".bat", ".cmd", ".com", ".msi", ".ps1", ".sh", ".app", ".scr", ".vbs",
                 ".jar", ".dll", ".apk", ".command", ".pkg", ".dmg", ".lnk", ".hta", ".wsf"}
_HERE = Path(__file__).with_name("artifact_runtime")
_HEAD = re.compile(rb"(?i)<head(?:\s[^>]*)?>")
_HTML = re.compile(rb"(?i)<html(?:\s[^>]*)?>")
_DOCTYPE = re.compile(rb"(?i)^\s*<!doctype[^>]*>")
_WHOLE = re.compile(rb"(?is)^\s*(<!--.*?-->\s*)*<!doctype\s")
_LANG = re.compile(r"^[a-z]{2}(-[A-Za-z]{2})?$")
_GIT_SHORT = re.compile(r"(?i)^git~[0-9]+$")


@lru_cache(maxsize=None)
def asset(name: str) -> bytes:
    """One of the runtime's files, as magpie embeds them (``runtime.js``,
    ``shell.js``, ``shell.css``)."""
    return (_HERE / name).read_bytes().rstrip(b"\n")


# The page (magpie runtime.go, store.go)

def whole(page: bytes) -> bool:
    """Whether ``page`` is a whole document, its doctype first (magpie ``Whole``)."""
    return bool(_WHOLE.match(page))


def served(page: bytes) -> bytes:
    """The page as a browser is given it: a fragment in a document of its
    own with a charset, a viewport and base styles (magpie ``Served``)."""
    if whole(page):
        return page
    low = page.lower()
    if b"<html" in low:
        return b"<!doctype html>\n" + page
    out = (b'<!doctype html>\n<html><head><meta charset="utf-8">\n<meta name="viewport" content="width=device-width, '
           b'initial-scale=1">\n<style>:root{color-scheme:light dark}body{margin:0;padding:16px;font:16px/1.5 '
           b'system-ui,-apple-system,"Segoe UI",sans-serif}</style>\n')
    if b"<title" not in low:
        out += b"<title>Artifact</title>\n"
    return out + b"</head><body>\n" + page + b"\n</body></html>\n"


def _script_json(value: Any) -> str:
    """JSON that no ``</script>`` in it ends early (Go's json.Marshal)."""
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def origin_of(request: Any) -> str:
    """This server's origin as the browser names it (magpie ``requestOrigin``)."""
    scheme = getattr(getattr(request, "url", None), "scheme", "") or "http"
    return f"{'https' if scheme in ('https', 'wss') else 'http'}://{request.headers.get('host') or ''}"


def runtime_config(a: store.Artifact, n: int, ref: str, origin: str) -> dict[str, Any]:
    """What the page's runtime is told of it (magpie ``PageRuntime``)."""
    v = a.version(n) or a.latest()
    caps = {k: (value if value is not None else {}) for k, value in (v.capabilities or {}).items()
            if k in store.CAPABILITIES}
    out: dict[str, Any] = {"api": path_of(ref) + API_DIR.rstrip("/"), "token": store.page_token(a.id), "caps": caps,
                           "viewer": {"id": store.viewer_id()}, "version": v.n, "home": path_of(a.id),
                           "origin": origin}
    if n > 0:
        out["pinned"] = True
    return out


def shared_runtime() -> dict[str, Any]:
    """A reader's runtime: ``window.claude`` there, every capability null
    (magpie ``SharedRuntime(nil)``)."""
    return {"api": "", "token": "", "caps": {}, "viewer": {"id": ""}, "shared": True}


def with_runtime(page: bytes, config: dict[str, Any]) -> bytes:
    """The page with the runtime in it, ahead of its own scripts: right after
    ``<head>``, else ``<html>``, else the doctype, else first (magpie ``WithRuntime``)."""
    tag = b"<script>" + asset("runtime.js") + b"(" + _script_json(config).encode() + b");</script>"
    at = 0
    for pattern in (_HEAD, _HTML, _DOCTYPE):
        found = pattern.search(page)
        if found:
            at = found.end()
            break
    return page[:at] + tag + page[at:]


def content_type(name: str) -> str:
    """The Content-Type a file is served with, by its name (magpie ``artifactType``)."""
    ext = PurePosixPath(name).suffix.lower()
    known = {".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
             ".cjs": "text/javascript; charset=utf-8", ".html": "text/html; charset=utf-8",
             ".htm": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
             ".json": "application/json; charset=utf-8", ".map": "application/json; charset=utf-8",
             ".svg": "image/svg+xml", ".csv": "text/csv; charset=utf-8", ".md": "text/plain; charset=utf-8",
             ".txt": "text/plain; charset=utf-8", ".tsv": "text/plain; charset=utf-8", "": "text/plain; charset=utf-8",
             ".wasm": "application/wasm", ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
             ".otf": "font/otf"}
    if ext in known:
        return known[ext]
    return mimetypes.guess_type("x" + ext)[0] or "application/octet-stream"


# The viewer's shell (magpie shell.go)

def shell_page(config: dict[str, Any]) -> tuple[bytes, str]:
    """The shell's HTML, and the nonce its CSP must allow (magpie ``ShellPage``)."""
    nonce = base64.urlsafe_b64encode(secrets.token_bytes(18)).decode().rstrip("=")
    title = html.escape(config.get("title") or "")
    out = ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
           'content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="referrer" content="no-referrer">'
           f"<title>{title}</title>").encode()
    if config.get("app"):
        out += f'<link rel="icon" href="{html.escape(config["app"] + "/" + APP_ICON + "192.png")}">'.encode()
        if not config.get("pinned"):
            out += f'<link rel="manifest" href="{html.escape(config["app"] + "/" + APP_MANIFEST)}">'.encode()
    out += f'<style nonce="{nonce}">'.encode() + asset("shell.css")
    out += (f'</style></head><body><iframe id="page" title="{title}" allow="autoplay; clipboard-write; fullscreen">'
            f'</iframe><div id="ui"></div><script nonce="{nonce}">').encode()
    out += asset("shell.js") + b"(" + _script_json(config).encode() + b");</script></body></html>"
    return out, nonce


def shell_csp(nonce: str) -> str:
    """The shell's own script and style alone, the page in a frame from this
    server, nothing framing it (magpie ``ShellCSP``)."""
    return (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; frame-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; manifest-src 'self'; worker-src 'self'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'")


# Installing it as an app (magpie app.go)

def manifest(a: store.Artifact, home: str, api: str) -> bytes:
    name = a.title.strip() or a.id
    short = name if len(name) <= 24 else name[:23].strip() + "…"
    return json.dumps({"id": home, "name": name, "short_name": short, "start_url": home, "scope": home,
                       "display": "standalone", "background_color": "#ffffff",
                       "icons": [{"src": f"{api}/{APP_ICON}{s}.png", "sizes": f"{s}x{s}", "type": "image/png",
                                  "purpose": "any"} for s in APP_ICON_SIZES]},
                      ensure_ascii=False, separators=(",", ":")).encode()


_OFFLINE_WORDS = {
    "en": ("OpenProgram isn't running", "Open OpenProgram and this app opens with it."),
    "zh": ("OpenProgram 没有在运行", "打开 OpenProgram，这个应用就会打开。"),
    "zh-TW": ("OpenProgram 沒有在執行", "打開 OpenProgram，這個應用程式就會打開。"),
    "ja": ("OpenProgram が起動していません", "OpenProgram を開くと、このアプリも開きます。"),
    "de": ("OpenProgram läuft nicht", "Öffne OpenProgram, dann öffnet sich diese App."),
}


def offline_page(lang: str = "") -> str:
    """What the app shows while OpenProgram can't be reached: it tries again
    every few seconds (magpie ``offlinePage``)."""
    words = _OFFLINE_WORDS.get(lang)
    pick = ""
    if words is None:
        words, lang = _OFFLINE_WORDS["en"], "en"
        pick = ('<script>(function(){var w=' + json.dumps(_OFFLINE_WORDS, ensure_ascii=False) +
                ',l=(navigator.language||"en").toLowerCase(),k=/^zh-(tw|hk|mo|hant)/.test(l)?"zh-TW":l.slice(0,2);'
                'var x=w[k];if(x){document.documentElement.lang=k;document.querySelector("h1").textContent=x[0];'
                'document.querySelector("p").textContent=x[1];}})();</script>')
    return (f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="3"><title>OpenProgram'
            '</title><style>html{color-scheme:light dark}body{margin:0;min-height:100vh;display:grid;'
            'place-content:center;gap:6px;text-align:center;font:14px/1.45 -apple-system,BlinkMacSystemFont,'
            '"Segoe UI",system-ui,sans-serif;color:#1d1d1f;background:#fff}h1{margin:0;font-size:17px;font-weight:600}'
            'p{margin:0;color:#6e6e73}@media(prefers-color-scheme:dark){body{color:#f5f5f7;background:#1c1c1e}'
            f'p{{color:#98989d}}}}</style></head><body><h1>{words[0]}</h1><p>{words[1]}</p>{pick}</body></html>')


def app_worker_js(lang: str = "") -> bytes:
    """The app's service worker (magpie ``AppWorkerJS``): navigation preload
    for its window and frames, and the offline page when OpenProgram isn't there."""
    return ('"use strict";\nconst OFF = ' + json.dumps(offline_page(lang), ensure_ascii=False) + """;
const off = () => new Response(OFF, { status: 503, headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => {
  const np = self.registration.navigationPreload;
  e.waitUntil(Promise.all([np ? np.enable() : null, self.clients.claim()]));
});
self.addEventListener("fetch", (e) => {
  const r = e.request;
  if (r.mode !== "navigate" || !self.registration.navigationPreload) return;
  if (r.destination !== "document") {
    e.respondWith(Promise.resolve(e.preloadResponse).then((p) => p || fetch(r)));
    return;
  }
  e.respondWith(Promise.resolve(e.preloadResponse).then((p) => p || fetch(r), off).catch(off));
});
""").encode()


_COLORS = ((0x4a, 0x5d, 0x8f), (0x3f, 0x7a, 0x6b), (0x9a, 0x5a, 0x44), (0x5f, 0x63, 0x6e),
           (0x74, 0x5c, 0x9a), (0x3b, 0x6f, 0xa3), (0x86, 0x6a, 0x3a), (0x4b, 0x7a, 0x50))


def _fnv32a(text: str) -> int:
    h = 0x811C9DC5
    for byte in text.encode():
        h = ((h ^ byte) * 0x01000193) & 0xFFFFFFFF
    return h


def _cover(px: float, py: float, x: float, y: float, w: float, h: float, r: float) -> float:
    """How much of the pixel centred at (px, py) a rounded rectangle covers."""
    qx = abs(px - (x + w / 2)) - (w / 2 - r)
    qy = abs(py - (y + h / 2)) - (h / 2 - r)
    d = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r
    return min(max(0.5 - d, 0.0), 1.0)


@lru_cache(maxsize=32)
def _icon(color: int, size: int) -> bytes:
    bg = _COLORS[color]
    s = float(size)
    inset, side = s * 0.1, s * 0.8
    sheet = (s * 0.36, s * 0.31, s * 0.28, s * 0.38, s * 0.03)
    lines = [(s * 0.41, s * (0.40 + i * 0.08), s * 0.18, s * 0.025, s * 0.0125) for i in range(3)]
    rows = []
    for j in range(size):
        py = j + 0.5
        row = bytearray(b"\x00")
        for i in range(size):
            px = i + 0.5
            a = _cover(px, py, inset, inset, side, side, side * 0.225)
            if a <= 0:
                row += b"\x00\x00\x00\x00"
                continue
            white = 0.0
            if sheet[0] - 1 <= px <= sheet[0] + sheet[2] + 1 and sheet[1] - 1 <= py <= sheet[1] + sheet[3] + 1:
                white = _cover(px, py, *sheet)
                for line in lines:
                    if line[1] - 1 <= py <= line[1] + line[3] + 1:
                        white *= 1 - _cover(px, py, *line)
            row += bytes(round(c + (255 - c) * white) for c in bg) + bytes((round(a * 255),))
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


def app_icon_png(a: store.Artifact, size: int) -> bytes:
    """The artifact's icon (magpie ``AppIconPNG``): a rounded square in its
    own colour with a white page on it."""
    return _icon(_fnv32a(a.id) % len(_COLORS), size)


# Answers

def _headers(page: bool) -> dict[str, str]:
    out = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if page:
        out["Access-Control-Allow-Origin"] = "*"
    return out


def _error(status: int, code: str, message: str, *, page: bool = True, headers: Optional[dict[str, str]] = None,
           **more: Any):
    from fastapi.responses import JSONResponse
    return JSONResponse({"error": {"code": code, "message": message, **more}}, status_code=status,
                        headers={**_headers(page), **(headers or {})})


def _ok(body: Any, *, page: bool = True):
    from fastapi.responses import JSONResponse
    return JSONResponse(body, headers=_headers(page))


def _plain(status: int, message: str):
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(message + "\n", status_code=status,
                             headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


class _MinuteLimit:
    """At most ``most`` calls a minute for each key (magpie ``newMinuteLimit``)."""

    def __init__(self, most: int) -> None:
        self.most = most
        self._lock = threading.Lock()
        self._by: dict[str, deque[float]] = {}

    def allow(self, key: str, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            calls = self._by.setdefault(key, deque())
            while calls and now - calls[0] >= 60:
                calls.popleft()
            if len(calls) >= self.most:
                return False
            calls.append(now)
            return True


publishes = _MinuteLimit(PUBLISH_MOST)
uploads = _MinuteLimit(UPLOAD_MOST)
lines = _MinuteLimit(TTS_MOST)
pieces = _MinuteLimit(DICTATION_MOST)
mcp_calls = _MinuteLimit(MCP_MOST)
file_calls = _MinuteLimit(FILES_MOST)


def _here(request: Any) -> bool:
    """From this computer, at its own name (magpie ``local`` and ``loopbackHost``)."""
    return mcp_serve.local(request) and bool(_loopback_host(request))


async def _body(request: Any, most: int) -> Optional[bytes]:
    """The request's body, ``None`` when it is over ``most`` bytes."""
    got = bytearray()
    async for part in request.stream():
        got += part
        if len(got) > most:
            return None
    return bytes(got)


def _json_call(raw: Optional[bytes]) -> Optional[dict[str, Any]]:
    if raw is None:
        return None
    try:
        c = json.loads(raw or b"{}")
    except ValueError:
        return None
    return c if isinstance(c, dict) else None


def _version_of(a: store.Artifact, n: int, asked: Any) -> int:
    """The version a shell's call is about: the one it names, else the one shown."""
    if isinstance(asked, int) and not isinstance(asked, bool) and asked > 0:
        return asked
    return n if n > 0 else a.latest().n


def _declares(v: Optional[store.Version], name: str) -> bool:
    return v is not None and name in (v.capabilities or {})


# Serving

async def serve(request: Any, rest: str):
    """``/gateway/artifacts/<ref>/<path>``: the page or a file of it, its
    runtime's calls under ``_api/``, an asset at ``_blob/<id>`` (magpie
    ``artifactPage``, ``serveArtifact``, ``artifactBlob``)."""
    from fastapi.responses import RedirectResponse

    reader = not mcp_serve.local(request)
    if not reader and not _loopback_host(request):
        # from this computer, at its own name only: a page rebound to
        # 127.0.0.1 by its DNS (another Host) reads nothing here
        return _plain(403, "an artifact opens in a browser on this computer")
    if rest.startswith("_blob/"):
        if reader:
            # one of a page the user shared is served to anyone at its own
            # address, as its link's visitors' frame asks for it there
            # (artifact_share.py, magpie shares.js ``blobContent``)
            from .artifact_share import asset_shared
            if request.method not in ("GET", "HEAD") or not await asyncio.to_thread(
                    asset_shared, rest[len("_blob/"):]):
                return _plain(403, "an artifact's assets open in a browser on this computer")
        return await _blob(request, rest[len("_blob/"):])
    ref, slash, name = (rest or "").partition("/")
    ident, n = ref_of(ref)
    if not ident or ref != (f"{ident}@{n}" if n else ident):
        return _plain(404, "no such artifact here")
    if not slash:
        # the page's relative links are to its own folder
        return RedirectResponse(path_of(ident, n), status_code=302)
    if name.startswith(API_DIR):
        if reader:
            # a reader's page reaches none of its runtime here
            return _plain(404, "no such file here")
        what = name[len(API_DIR):]
        if request.method == "POST":
            return await api(request, ident, n, what)
        if what == "events":
            return await events(request, ident, n)
        if what == "shell":
            return await shell_events(request, ident, n)
        if n == 0:
            return await _app(request, ident, what)
        return _plain(404, "no such file here")
    if request.method not in ("GET", "HEAD"):
        return _plain(405, "an artifact is read with GET")
    return await _file(request, ident, n, ref, name, reader)


async def _file(request: Any, ident: str, n: int, ref: str, name: str, reader: bool):
    from fastapi.responses import Response
    try:
        where, a = await asyncio.to_thread(store.file, ident, n, name)
        body = await asyncio.to_thread(where.read_bytes)
    except (store.NotFound, FileNotFoundError):
        return _plain(404, "no such artifact, version or file here")
    except OSError as exc:
        return _plain(500, f"the artifact can't be read: {exc}")
    page = name in ("", store.PAGE)
    if page and not reader and request.headers.get("sec-fetch-dest") == "document":
        # a tab gets the viewer's shell, which frames the page (served
        # below, to the frame) and draws its comments
        return _shell(request, a, ref, n)
    kind = content_type(name)
    headers = {"Content-Security-Policy": PAGE_CSP, "X-Content-Type-Options": "nosniff",
               "Referrer-Policy": "no-referrer", "Access-Control-Allow-Origin": "*"}
    if page:
        kind = "text/html; charset=utf-8"
        body = served(body)
    if kind.startswith("text/html"):
        # the page's runtime, and the token to its store, go into what a
        # browser navigates to alone (magpie ``artifactRuntimeFor``)
        headers["Vary"] = "Sec-Fetch-Mode, Sec-Fetch-Dest" if page else "Sec-Fetch-Mode"
        if reader:
            body = with_runtime(body, shared_runtime())
        elif (request.headers.get("sec-fetch-mode") or "") in ("", "navigate"):
            body = with_runtime(body, runtime_config(a, n, ref, origin_of(request)))
    if n:
        headers["Cache-Control"] = "private, max-age=31536000, immutable"
    else:
        headers["Cache-Control"] = "no-cache"
        headers["ETag"] = f'"{a.id}-{a.latest().n}"'
    return Response(b"" if request.method == "HEAD" else body, media_type=kind, headers=headers)


def _shell(request: Any, a: store.Artifact, ref: str, n: int):
    """The viewer's shell for the page at ``ref`` (magpie ``artifactShell``)."""
    from fastapi.responses import Response
    v = a.version(n)
    query = request.url.query
    config = {"api": path_of(ref) + API_DIR.rstrip("/"), "token": store.shell_token(a.id), "id": a.id,
              "title": a.title, "src": path_of(ref) + (f"?{query}" if query else ""),
              "version": v.n if v is not None else a.latest().n, "origin": origin_of(request), "lang": "",
              "app": path_of(a.id) + API_DIR.rstrip("/")}
    if n > 0:
        config["pinned"] = True
    page, nonce = shell_page(config)
    headers = {"Vary": "Sec-Fetch-Mode, Sec-Fetch-Dest", "Content-Security-Policy": shell_csp(nonce),
               "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
    return Response(b"" if request.method == "HEAD" else page, media_type="text/html; charset=utf-8", headers=headers)


async def _app(request: Any, ident: str, name: str):
    """What installs the artifact as an app (magpie ``artifactApp``)."""
    from fastapi.responses import Response
    try:
        a = await asyncio.to_thread(store.get, ident)
    except store.NotFound:
        return _plain(404, "no such artifact here")
    home = path_of(ident)
    api_path = home + API_DIR.rstrip("/")
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"}
    if name == APP_MANIFEST:
        return Response(manifest(a, home, api_path), media_type="application/manifest+json", headers=headers)
    if name == APP_WORKER:
        headers.update({"Service-Worker-Allowed": home, "Content-Security-Policy": "default-src 'none'; connect-src 'self'"})
        return Response(app_worker_js(""), media_type="text/javascript; charset=utf-8", headers=headers)
    if name.startswith(APP_ICON) and name.endswith(".png"):
        size = name[len(APP_ICON):-4]
        if size.isdigit() and int(size) in APP_ICON_SIZES:
            body = await asyncio.to_thread(app_icon_png, a, int(size))
            return Response(body, media_type="image/png", headers=headers)
    return _plain(404, "no such file here")


async def _blob(request: Any, aid: str):
    from fastapi.responses import Response
    if request.method not in ("GET", "HEAD"):
        return _plain(405, "an asset is read with GET")
    try:
        where, found = await asyncio.to_thread(assets.blob, aid)
        body = await asyncio.to_thread(where.read_bytes)
    except (store.NotFound, OSError):
        return _plain(404, "no such asset here")
    kind = str(found.get("contentType") or "application/octet-stream")
    headers = {"X-Content-Type-Options": "nosniff", "Access-Control-Allow-Origin": "*",
               "Cross-Origin-Resource-Policy": "cross-origin", "Cache-Control": "no-cache", "ETag": f'"{aid}"'}
    if kind != "application/pdf":
        headers["Content-Security-Policy"] = BLOB_CSP
    if request.headers.get("if-none-match") == f'"{aid}"':
        return Response(status_code=304, headers=headers)
    return Response(b"" if request.method == "HEAD" else body, media_type=kind, headers=headers)


# The runtime's calls (magpie artifacts_api.go and the rest)

def _open(ident: str, n: int, token: Any, *caps: str):
    """``(artifact, None)`` when the page's token opens a version that
    declares one of ``caps``, else ``(None, error)`` (magpie ``artifactAPIOpen``)."""
    if not store.page_token_ok(ident, str(token or "")):
        return None, _error(403, "not_granted", "this isn't the artifact's own page")
    try:
        a = store.get(ident)
    except store.NotFound:
        return None, _error(404, "revoked", "the artifact is gone")
    v = a.version(n)
    if v is None:
        return None, _error(404, "revoked", "no such version")
    if not any(_declares(v, c) for c in caps):
        return None, _error(403, "not_granted", f"this version of the page doesn't declare {' or '.join(caps)}")
    return a, None


async def api(request: Any, ident: str, n: int, what: str):
    """One POST of the page's runtime or of its shell."""
    if what == "upload":
        return await upload(request, ident, n)
    if what == "dictation":
        return await dictation(request, ident, n)
    most = {"publish": PUBLISH_BODY, "sample": _sample_most(), "mcp": MCP_INPUT + (64 << 10), "files": 32 << 10,
            "comments": 64 << 10, "tts": 16 << 10}.get(what, API_BODY)
    raw = await _body(request, most)
    if raw is None:
        code = {"publish": "too_large", "sample": "prompt_too_large"}.get(what, "invalid_argument")
        return _error(413, code, f"a call is at most {most >> 10} KiB")
    c = _json_call(raw)
    if c is None:
        return _error(400, "transform_error", "the call isn't a JSON object")
    if what == "db":
        a, refused = _open(ident, n, c.get("t"), "db")
        return refused or await asyncio.to_thread(_db_call, ident, c)
    if what == "publish":
        a, refused = _open(ident, n, c.get("t"), "artifact", "self")
        return refused or await asyncio.to_thread(_publish_call, a, c)
    if what == "meta":
        a, refused = _open(ident, n, c.get("t"), "artifact", "self")
        return refused or await asyncio.to_thread(_meta_call, c)
    if what == "assets":
        a, refused = _open(ident, n, c.get("t"), "assets")
        return refused or await asyncio.to_thread(_assets_call, ident, c)
    if what == "sample":
        a, refused = _open(ident, n, c.get("t"), "sample")
        return refused or await _sample_call(a, n, c)
    if what == "comments":
        return await asyncio.to_thread(_comments_call, ident, n, c)
    if what == "tts":
        return await tts(ident, n, c)
    if what == "mcp":
        return await _mcp_call(ident, n, c)
    if what == "files":
        return await asyncio.to_thread(_files_call, ident, n, c)
    return _error(404, "not_granted", f"{what!r} isn't a call of the page's runtime")


def _sample_most() -> int:
    from .artifact_sample import BODY_MOST
    return BODY_MOST


def _db_call(ident: str, c: dict[str, Any]):
    """A store call of the page (magpie ``artifactDB``)."""
    op, path = c.get("op"), str(c.get("path") or "")
    data = c.get("data")
    try:
        if op == "get":
            return _ok({"doc": store.doc(ident, path)})
        if op == "query":
            limit = c.get("limit") if isinstance(c.get("limit"), int) else 0
            docs = store.query(ident, str(c.get("collection") or ""), where=c.get("where") or [],
                               order_by=str(c.get("orderBy") or ""), desc=bool(c.get("desc")), limit=limit)
            return _ok({"docs": docs})
        if op in ("set", "update", "delete"):
            store.batch(ident, [{"op": op, "path": path, "data": data if data is not None else {}}])
            return _ok({})
        if op == "acquire":
            ms = c.get("ttlMs") if isinstance(c.get("ttlMs"), (int, float)) else 0
            lease = store.acquire(ident, path, str(c.get("holder") or ""), min(ms, 3_600_000) / 1000.0,
                                  data if isinstance(data, dict) else None)
            return _ok({"lease": lease})
    except store.Quota as exc:
        return _error(400, "quota_exceeded", str(exc))
    except store.Refused as exc:
        return _error(400, "invalid_argument", str(exc))
    except store.NotFound:
        return _error(404, "revoked", "the artifact is gone")
    return _error(400, "capability_removed", f"{json.dumps(op)} isn't a store call")


def _text_type(kind: str) -> bool:
    kind = kind.lower().split(";", 1)[0]
    return kind.startswith("text/") or kind in ("application/json", "application/javascript", "application/xml",
                                                "image/svg+xml", "application/manifest+json")


class _Invalid(Exception):
    pass


def _files_of(given: dict[str, Any]) -> tuple[Optional[bytes], dict[str, Optional[bytes]], dict[str, Optional[str]]]:
    """A page's files publish (magpie ``artifactFiles``): ``(page, files, if_match)``."""
    if not given:
        raise _Invalid("name the files that changed")
    page: Optional[bytes] = None
    files: dict[str, Optional[bytes]] = {}
    guard: dict[str, Optional[str]] = {}
    for name, value in given.items():
        gone = value is None or isinstance(value, dict) and value.get("delete") is True
        if value is not None and not isinstance(value, dict):
            raise _Invalid(f"{name}: a file is {{text}}, {{base64}} or null")
        key = name
        if name == store.PAGE:
            if gone:
                raise _Invalid(f"{store.PAGE} is the page: it can't be deleted")
        else:
            try:
                key = store.clean_path(name)
            except store.Refused as exc:
                raise _Invalid(str(exc)) from None
        f = value or {}
        if "ifMatch" in f:
            if f["ifMatch"] is not None and not isinstance(f["ifMatch"], str):
                raise _Invalid(f"{name}: ifMatch is a sha256 or null")
            guard[key] = f["ifMatch"]
        text, b64, kind = f.get("text"), f.get("base64"), f.get("contentType") or ""
        body: Optional[bytes] = None
        if gone:
            pass
        elif text is not None and b64 is not None:
            raise _Invalid(f"{name}: its content is text or bytes, not both")
        elif isinstance(text, str):
            if kind and not _text_type(kind):
                raise _Invalid(f"{name}: text goes as a text type, not {kind}; send bytes as a Blob")
            body = text.encode("utf-8")
        elif isinstance(b64, str):
            try:
                body = base64.b64decode(b64, validate=True)
            except (ValueError, TypeError):
                raise _Invalid(f"{name}: its bytes don't read") from None
        else:
            raise _Invalid(f"{name}: give its content, or null to delete it")
        if kind and (kind != kind.lower() or ";" in kind or "/" not in kind or " " in kind):
            raise _Invalid(f"{name}: {json.dumps(kind)} isn't a bare media type")
        if key == store.PAGE:
            if not whole(body or b""):
                raise _Invalid(f"{store.PAGE} must be a whole document, <!doctype html> first")
            page = body
            continue
        files[key] = body
    return page, files, guard


def changed(ident: str, before: int, after: int) -> Optional[list[dict[str, Any]]]:
    """The files that differ between two versions (magpie ``artifactChanged``)."""
    if before <= 0 or after <= 0:
        return None
    if before == after:
        return []
    try:
        a = store.get(ident)
    except store.NotFound:
        return None
    was, now = a.version(before), a.version(after)
    if was is None or now is None:
        return None
    out = []
    for name in sorted({store.PAGE, *was.files, *now.files}):
        old, new = store.file_sha(ident, before, name), store.file_sha(ident, after, name)
        if old != new:
            out.append({"path": name, "sha256": new})
    return out


def _publish_call(a: store.Artifact, c: dict[str, Any]):
    """The page saving itself (magpie ``artifactPublish``)."""
    latest = a.latest()
    caps = latest.capabilities or {}
    declared = [caps[k] for k in ("artifact", "self") if k in caps]
    if not declared:
        return _error(403, "not_declared", "the artifact's newest version doesn't declare artifact")
    if not any(not isinstance(d, dict) or d.get("publish") is not False for d in declared):
        return _error(403, "not_granted", "the artifact declares artifact with publish: false")
    base = c.get("base") if isinstance(c.get("base"), int) and not isinstance(c.get("base"), bool) else 0
    page: Optional[bytes] = None
    files: dict[str, Optional[bytes]] = {}
    guard: dict[str, Optional[str]] = {}
    given = c.get("files")
    if ("html" in c and c["html"] is not None) == (given is not None):
        return _error(400, "invalid_content", "publish takes the page's html or its files")
    if isinstance(c.get("html"), str):
        page = c["html"].encode("utf-8")
        if not whole(page):
            return _error(400, "invalid_content", "the page must be a whole document, <!doctype html> first")
    else:
        if not isinstance(given, dict):
            return _error(400, "invalid_content", "files is an object of paths")
        try:
            page, files, guard = _files_of(given)
        except _Invalid as exc:
            return _error(400, "invalid_content", str(exc))
        if guard and len(guard) == len(given):
            base = 0
    if base <= 0 and not guard:
        base = latest.n
    if not publishes.allow(a.id):
        return _error(429, "rate_limited", f"a page publishes at most {PUBLISH_MOST} times a minute: save several "
                                           "changes at once")
    every = given is not None and bool(guard) and len(guard) == len(given)
    try:
        done = store.publish(ident=a.id, page=page, files=files or None, base=base, agent=store.PAGE_AGENT,
                             if_match=guard or None)
    except store.FileConflict as exc:
        more: dict[str, Any] = {"live": str(exc.newest), "paths": exc.paths}
        if every:
            more["changed"] = changed(a.id, int(c.get("base") or 0), exc.newest)
        return _error(409, "conflict", str(exc) or "a file changed since it was read", **more)
    except store.Conflict as exc:
        try:
            now = store.get(a.id).latest().n
        except store.NotFound:
            now = latest.n
        return _error(409, "conflict", str(exc), live=str(now))
    except store.NotFound:
        return _error(404, "revoked", "the artifact is gone")
    except store.Refused as exc:
        said = str(exc)
        if "files besides its page" in said:
            return _error(400, "invalid_content", said, limit={"kind": "files", "max": store.MAX_FILES})
        if "bytes" in said:
            return _error(413, "too_large", said)
        return _error(400, "invalid_content", said)
    v = done.latest()
    out: dict[str, Any] = {"version": str(v.n)}
    if guard:
        shas = {}
        for name in [*(k for k, body in files.items() if body is not None), *([store.PAGE] if page else [])]:
            sha = store.file_sha(done.id, v.n, name)
            if sha:
                shas[name] = sha
        out["shas"] = shas
    if every:
        out["changed"] = changed(done.id, int(c.get("base") or 0), v.n - 1)
    return _ok(out)


def linked(ref: Any) -> str:
    """The artifact a link or id names, ``""`` for none (magpie ``artifactLinked``)."""
    raw = str(ref or "").strip()
    if raw.startswith(("http://", "https://")):
        raw = urlsplit(raw).path
        if not raw.startswith(PAGE_PATH):
            return ""
    return ref_of(raw)[0]


def _meta_call(c: dict[str, Any]):
    """The titles of the artifacts a page links to (magpie ``artifactMeta``)."""
    out: dict[str, Any] = {}
    ids: set[str] = set()
    for ref in c.get("refs") or []:
        if not isinstance(ref, str):
            continue
        entry = {"id": "", "title": "", "type": None}
        out[ref] = entry
        ident = linked(ref)
        if not ident or ident not in ids and len(ids) >= META_MOST:
            continue
        ids.add(ident)
        try:
            a = store.get(ident)
        except store.NotFound:
            continue
        entry["id"], entry["title"] = a.id, a.title
    return _ok({"artifacts": out})


def _asset_error(exc: Exception):
    if isinstance(exc, assets.AssetError):
        status = {"too_large": 413, "unsupported_type": 415, "invalid_request": 400}.get(exc.code, 409)
        return _error(status, exc.code, str(exc))
    if isinstance(exc, store.NotFound):
        return _error(409, "quota_or_state", "the artifact is gone")
    return _error(503, "store_unavailable", str(exc))


async def upload(request: Any, ident: str, n: int):
    """A file the page adds (magpie ``artifactUpload``)."""
    q = request.query_params
    a, refused = _open(ident, n, q.get("t"), "assets")
    if refused:
        return refused
    raw = await _body(request, assets.MAX_ASSET)
    if raw is None:
        return _error(413, "too_large", f"an asset is at most {assets.MAX_ASSET >> 20} MiB")
    if not uploads.allow(a.id):
        return _error(429, "rate_limited", f"a page uploads at most {UPLOAD_MOST} assets a minute")
    try:
        got = await asyncio.to_thread(assets.upload, a.id, raw, q.get("type") or "")
    except (assets.AssetError, store.NotFound, OSError) as exc:
        return _asset_error(exc)
    return _ok(assets.as_json(got))


def _assets_call(ident: str, c: dict[str, Any]):
    try:
        if c.get("op") == "list":
            found, used = assets.listed(ident)
            return _ok({"assets": [assets.as_json(x) for x in found], "usage": used})
        if c.get("op") == "delete":
            return _ok({"deleted": assets.delete(ident, str(c.get("ref") or ""))})
    except (assets.AssetError, store.NotFound, OSError) as exc:
        return _asset_error(exc)
    return _error(400, "invalid_request", "op is list or delete")


async def _sample_call(a: store.Artifact, n: int, c: dict[str, Any]):
    from fastapi.responses import StreamingResponse

    from . import artifact_sample
    try:
        lines_out = await artifact_sample.start(a.id, a.version(n) or a.latest(), c)
    except artifact_sample.SampleError as exc:
        return _error(exc.status, exc.code, exc.message, **({"reason": exc.reason} if exc.reason else {}))
    return StreamingResponse(lines_out, media_type="application/x-ndjson", headers=_headers(True))


def _comments_call(ident: str, n: int, c: dict[str, Any]):
    """The shell's comments calls, and the page's ``can`` (magpie ``artifactComments``)."""
    try:
        a = store.get(ident)
    except store.NotFound:
        return _error(404, "unavailable", "the artifact is gone", page=False)
    token = str(c.get("t") or "")
    shell = store.shell_token_ok(ident, token)
    op = c.get("op")
    if not shell:
        if not store.page_token_ok(ident, token):
            return _error(403, "not_granted", "this isn't the artifact's own page")
        v = a.version(n)
        if not _declares(v, "comments"):
            return _error(403, "not_granted", "this version of the page doesn't declare comments")
        decl = (v.capabilities or {}).get("comments")
        if isinstance(decl, dict) and decl.get("composer_only"):
            return _error(403, "not_granted", "the page declares comments as composer_only: it opens the composer, "
                                              "and writes nothing")
        if op in ("create", "reply", "resolve", "delete"):
            return _error(403, "consent_required", "a page's comments are written through OpenProgram's viewer, "
                                                   "which asks the viewer first")
        if op != "can":
            return _error(403, "not_granted", "a page writes comments; the shell lists them")
    version = _version_of(a, n, c.get("version"))
    me = store.viewer_id()
    thread, send = str(c.get("thread") or ""), c.get("send") is True
    try:
        if op == "list":
            out: Any = {"threads": comments.threads(ident), "version": a.latest().n,
                        "agent": comments.comment_agent(a), "me": me}
        elif op == "can":
            out = {"can": comments.comment_agent(a)["can"]}
        elif op == "create":
            if send and comments.comment_agent(a)["can"] != "available":
                raise comments.CommentError("claude_unavailable", "no agent can take it now; nothing was posted")
            t = comments.start(ident, anchor=c.get("anchor"), label=c.get("label"), detail=c.get("detail"),
                               quote=c.get("quote"), version=version, author=me, text=c.get("text"), sent=send)
            if send:
                comments.send(a, t["id"])
            out = {"threadId": t["id"], "commentId": t["comments"][0]["id"]}
        elif op == "reply":
            if send and comments.comment_agent(a)["can"] != "available":
                raise comments.CommentError("claude_unavailable", "no agent can take it now; nothing was posted")
            cm = comments.reply(ident, thread, me, c.get("text"), sent=send)
            if send:
                comments.send(a, thread)
            out = {"threadId": thread, "commentId": cm["id"]}
        elif op == "send":
            if comments.comment_agent(a)["can"] != "available":
                raise comments.CommentError("claude_unavailable", "no agent can take it now")
            comments.thread(ident, thread)
            comments.send(a, thread)
            out = {}
        elif op == "stop":
            comments.stop(ident, thread)
            out = {}
        elif op == "resolve":
            comments.resolve(ident, thread, c.get("resolved") is True)
            out = {}
        elif op == "delete":
            if c.get("comment"):
                comments.delete_comment(ident, thread, str(c["comment"]))
            else:
                comments.stop(ident, thread)
                comments.delete_thread(ident, thread)
            out = {}
        else:
            raise comments.CommentError("capability_removed", f"{op} isn't a comments call")
    except comments.CommentError as exc:
        return _error(404 if exc.code == "not_found" else 400, exc.code, str(exc), page=not shell)
    except store.NotFound:
        return _error(404, "unavailable", "the artifact is gone", page=not shell)
    return _ok(out, page=not shell)


_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_MARKS = re.compile(r"(?m)^\s{0,3}(#{1,6}\s+|>\s?|[-*+]\s+|\d+\.\s+)|[*_`~]+")
_MD_FENCES = re.compile(r"(?s)```[^\n]*\n(.*?)```")


def plain_of_markdown(text: str) -> str:
    """Markdown read as plain words (magpie ``plainOfMarkdown``)."""
    text = _MD_FENCES.sub(r"\1", text)
    text = _MD_LINK.sub(r"\1", text)
    return _MD_MARKS.sub("", text).strip()


async def tts(ident: str, n: int, c: dict[str, Any]):
    """A line the page reads aloud, as MP3, with the text-to-speech chosen
    in Settings → Voice (magpie ``artifactTTS``)."""
    from fastapi.responses import Response

    from . import speech_port
    try:
        a = store.get(ident)
    except store.NotFound:
        return _error(404, "unavailable", "the artifact is gone", page=False)
    if not store.shell_token_ok(ident, str(c.get("t") or "")):
        return _error(403, "not_granted", "only the viewer's shell reads a page aloud", page=False)
    if not _declares(a.version(_version_of(a, n, c.get("version"))), "tts"):
        return _error(403, "not_granted", "this version of the page doesn't declare tts", page=False)
    text = plain_of_markdown(str(c.get("text") or "").strip())
    if not text or len(text) > TTS_TEXT:
        return _error(400, "invalid_argument", f"a line is 1 to {TTS_TEXT} characters", page=False)
    voice = str(c.get("voice") or "buttery")
    if voice not in VOICES:
        return _error(400, "invalid_argument", "voice is buttery, airy, glassy or rounded", page=False)
    if not lines.allow(a.id):
        return _error(429, "rate_limited", f"a page reads at most {TTS_MOST} lines a minute", page=False,
                      headers={"Retry-After": "10"})
    try:
        said = await asyncio.to_thread(speech_port.speak, text, voice)
    except speech_port.Unavailable as exc:
        return _error(503, "unavailable", str(exc), page=False)
    except Exception as exc:  # noqa: BLE001 - the engine's failure is the page's
        return _error(503, "unavailable", f"the line couldn't be read aloud: {exc}", page=False)
    return Response(said, media_type="audio/mpeg", headers=_headers(False))


async def dictation(request: Any, ident: str, n: int):
    """A piece of what the viewer says, as text, with the speech-to-text
    chosen in Settings → Voice (magpie ``artifactDictation``)."""
    from . import speech_port
    h = request.headers
    try:
        a = store.get(ident)
    except store.NotFound:
        return _error(404, "unavailable", "the artifact is gone", page=False)
    if not store.shell_token_ok(ident, h.get("x-openprogram-token") or ""):
        return _error(403, "not_granted", "only the viewer's shell takes dictation", page=False)
    asked = h.get("x-openprogram-version") or ""
    if not _declares(a.version(_version_of(a, n, int(asked) if asked.isdigit() else 0)), "dictation"):
        return _error(403, "not_granted", "this version of the page doesn't declare dictation", page=False)
    kind = (h.get("content-type") or "").split(";", 1)[0].strip().lower()
    if kind not in AUDIO_TYPES:
        return _error(400, "invalid_argument", "a piece of dictation is audio/webm, audio/ogg, audio/mp4 or audio/wav",
                      page=False)
    lang = h.get("x-openprogram-language") or ""
    if lang and not _LANG.match(lang):
        return _error(400, "invalid_argument", "language is a two-letter language, optionally with a region (es, "
                                               "es-MX)", page=False)
    audio = await _body(request, DICTATION_AUDIO)
    if not audio:
        return _error(400, "invalid_argument", f"a piece of dictation is 1 byte to {DICTATION_AUDIO >> 20} MiB",
                      page=False)
    if not pieces.allow(a.id):
        return _error(429, "rate_limited", f"a page takes at most {DICTATION_MOST} pieces of dictation a minute",
                      page=False, headers={"Retry-After": "10"})
    try:
        text = await asyncio.to_thread(speech_port.transcribe, audio, kind, lang)
    except speech_port.Unavailable as exc:
        return _error(503, "unavailable", str(exc), page=False)
    except Exception as exc:  # noqa: BLE001 - the engine's failure is the page's
        return _error(503, "unavailable", f"the dictation couldn't be read: {exc}", page=False)
    return _ok({"text": text}, page=False)


# The page's MCP tools, through the shell (magpie artifacts_pagemcp.go)

def _manifest(v: Optional[store.Version]) -> Optional[list[dict[str, Any]]]:
    decl = (v.capabilities or {}).get("mcp") if v is not None and _declares(v, "mcp") else None
    if v is None or not _declares(v, "mcp"):
        return None
    servers = decl.get("servers") if isinstance(decl, dict) else None
    return [s for s in servers or [] if isinstance(s, dict) and isinstance(s.get("server"), str)]


def _allows(manifest_: list[dict[str, Any]], server: str, tool: str) -> bool:
    for entry in manifest_:
        tools = entry.get("tools")
        if entry["server"] == server and isinstance(tools, list) and (tool in tools or "*" in tools):
            return True
    return False


def server_of(name: str, servers: list[dict[str, Any]]) -> str:
    """The connected server a manifest's name is: the one of that name, else,
    for ``host:<name>``, the one whose name reads so with anything outside
    ``[A-Za-z0-9_-]`` as ``_`` (magpie ``libraryServerOf``); ``""`` for none."""
    names = [str(s.get("name") or "") for s in servers]
    if name in names:
        return name
    host = name[5:] if name.startswith("host:") else ""
    if not host:
        return ""
    if host in names:
        return host
    return next((n for n in names if re.sub(r"[^A-Za-z0-9_-]", "_", n) == host), "")


def _tool_info(spec: dict[str, Any], schemas: bool) -> dict[str, Any]:
    """A tool as listTools gives it (magpie ``pageToolOf``)."""
    hints = {k: v for k, v in (spec.get("annotations") or {}).items()
             if k in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint") and isinstance(v, bool)}
    out: dict[str, Any] = {"name": spec.get("name"), "description": spec.get("description") or ""}
    if hints:
        out["annotations"] = hints
    if schemas:
        out["inputSchema"] = spec.get("inputSchema") or {"type": "object"}
        if spec.get("outputSchema"):
            out["outputSchema"] = spec["outputSchema"]
    return out


async def _mcp_call(ident: str, n: int, c: dict[str, Any]):
    """A page's call of an MCP tool its manifest names, through the shell
    (magpie ``artifactMCP``). The manifest is the whole of what it reaches;
    nothing asks the viewer, as OpenProgram adds no permission prompt."""
    from . import mcp_port

    def fail(status: int, code: str, message: str, server: str = "", **more: Any):
        if server:
            more["server"] = server
        return _error(status, code, message, page=False, **more)
    try:
        a = store.get(ident)
    except store.NotFound:
        return fail(404, "not_granted", "the artifact is gone")
    if not store.shell_token_ok(ident, str(c.get("t") or "")):
        return fail(403, "not_granted", "only the viewer's shell calls MCP tools")
    manifest_ = _manifest(a.version(_version_of(a, n, c.get("version"))))
    if manifest_ is None:
        return fail(403, "not_granted", "this version of the page doesn't declare mcp")
    servers = await asyncio.to_thread(mcp_port.hub_servers)
    op, server, tool = c.get("op"), str(c.get("server") or ""), str(c.get("tool") or "")
    if op == "list":
        out = []
        for entry in manifest_:
            name = server_of(entry["server"], servers)
            if not name:
                continue
            found = next(s for s in servers if s.get("name") == name)
            out.append({"server": entry["server"], "kind": "connector", "authStatus": "connected",
                        "tools": [_tool_info(t, False) for t in found.get("tools") or []
                                  if _allows(manifest_, entry["server"], str(t.get("name") or ""))]})
        return _ok({"servers": out, "manifest": manifest_}, page=False)
    if op not in ("describe", "call"):
        return fail(400, "bad_request", "op is list, describe or call")
    if not _allows(manifest_, server, tool):
        return fail(403, "not_in_manifest", f"{server}'s {tool} isn't in the page's manifest", server)
    name = server_of(server, servers)
    if not name:
        return fail(404, "server_not_connected", f"OpenProgram isn't connected to an MCP server called {server}: add "
                                                 "it in OpenProgram's MCP page", server)
    found = next(s for s in servers if s.get("name") == name)
    spec = next((t for t in found.get("tools") or [] if t.get("name") == tool), None)
    if op == "describe":
        if spec is None:
            return fail(400, "bad_request", f"{server} doesn't list {tool} now", server)
        return _ok(_tool_info(spec, True), page=False)
    if spec is not None and c.get("watch") and (spec.get("annotations") or {}).get("readOnlyHint") is False:
        return fail(400, "bad_request", f"{tool} changes things (readOnlyHint false): call it with callTool, never "
                                        "watch it", server)
    given = c.get("input")
    given = {} if given is None else given
    if not isinstance(given, dict):
        return fail(400, "bad_request", "a tool's input is a JSON object", server)
    if len(json.dumps(given)) > MCP_INPUT:
        return fail(400, "bad_request", f"a call's input is at most {MCP_INPUT >> 20} MiB", server)
    if not mcp_calls.allow(a.id):
        return fail(429, "rate_limited", f"a page makes at most {MCP_MOST} MCP calls a minute", server,
                    retryable=True, retryAfterMs=10000)
    wait = float(found.get("timeout") or 0) or MCP_WAIT
    started = time.time()
    try:
        result = await asyncio.wait_for(mcp_port.call_tool(name, tool, given), wait)
    except asyncio.TimeoutError:
        return fail(502, "server_unavailable", f"{server} didn't answer {tool} in {int(wait)} s", server,
                    retryable=True)
    except Exception as exc:  # noqa: BLE001 - the server's failure is the page's error
        return fail(502, "server_unavailable", f"the MCP server {server} couldn't run {tool}: {exc}", server,
                    retryable=True)
    finally:
        mcp_serve.note_call(agent="artifact", server=name, tool=tool, started=started,
                            millis=int((time.time() - started) * 1000), error="",
                            endpoint=path_of(a.id) + API_DIR + "mcp")
    if not isinstance(result, dict):
        return fail(502, "upstream_error", f"{server} answered something that isn't a tool's result", server)
    if result.get("isError"):
        said = next((str(b.get("text") or "").strip() for b in result.get("content") or []
                     if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()),
                    f"{tool} failed")
        return fail(200, "tool_error", said[:2000], server, result=result)
    out: dict[str, Any] = {"result": result}
    if spec is not None and _tool_info(spec, False).get("annotations"):
        out["annotations"] = _tool_info(spec, False)["annotations"]
    return _ok(out, page=False)


# The project's files, through the shell (magpie artifacts_pagefiles.go)

def _git_part(part: str) -> bool:
    name = part.rstrip(". ")
    return name.lower() == ".git" or bool(_GIT_SHORT.match(name))


def files_path(p: Any) -> Optional[str]:
    """A path in the project's folder, ``.`` for it, ``None`` for one that
    isn't (magpie ``filesPath``)."""
    if p in (None, "", "."):
        return "."
    if not isinstance(p, str) or len(p) > 4096 or "\\" in p or "\x00" in p or p.startswith("/") or p.endswith("/"):
        return None
    parts = p.split("/")
    if any(part in ("", ".", "..") or _git_part(part) for part in parts):
        return None
    return p


def _inside(folder: str, p: str) -> Optional[str]:
    """Where ``p`` is, its links followed, when that stays in ``folder`` and
    out of a git folder (magpie ``os.OpenRoot``, ``filesInGit``)."""
    base = os.path.realpath(folder)
    real = os.path.realpath(os.path.join(base, *p.split("/"))) if p != "." else base
    try:
        rel = os.path.relpath(real, base)
    except ValueError:
        return None
    if rel == ".":
        return real
    parts = rel.replace(os.sep, "/").split("/")
    if parts[0] == ".." or any(_git_part(part) for part in parts):
        return None
    return real


def revision(info: os.stat_result) -> str:
    """A file's revision (magpie ``filesRevision``): its size and time."""
    return hashlib.sha256(f"{info.st_size}:{info.st_mtime_ns}".encode()).hexdigest()[:16]


def _before(a: str, b: str) -> bool:
    pa, pb = a.split("/"), b.split("/")
    for x, y in zip(pa, pb):
        if x != y:
            return x < y
    return len(pa) < len(pb)


class _Full(Exception):
    pass


def files_list(folder: str, top: str, recursive: bool, cursor: str) -> tuple[list[dict[str, Any]], str]:
    """A folder's entries, a page at a time (magpie ``filesList``)."""
    out: list[dict[str, Any]] = []
    more = False

    def walk(rel: str, real: str) -> None:
        nonlocal more
        try:
            found = sorted(os.scandir(real), key=lambda e: e.name)
        except OSError:
            return
        for e in found:
            if _git_part(e.name):
                continue
            p = e.name if rel == "." else f"{rel}/{e.name}"
            folder_ = e.is_dir(follow_symlinks=False)
            descend = recursive and folder_
            if cursor and not _before(cursor, p):
                if descend and (p == cursor or cursor.startswith(p + "/")):
                    walk(p, e.path)
                continue
            if len(out) == FILES_PAGE:
                more = True
                raise _Full
            entry: dict[str, Any] = {"path": p, "isDirectory": folder_, "size": 0}
            if not folder_:
                try:
                    entry["size"] = e.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
            out.append(entry)
            if descend:
                walk(p, e.path)
    real = _inside(folder, top)
    if real is None or not os.path.isdir(real):
        raise FileNotFoundError(top)
    try:
        walk(top, real)
    except _Full:
        pass
    return out, out[-1]["path"] if more else ""


def _files_call(ident: str, n: int, c: dict[str, Any]):
    """The page's project files, through the shell (magpie ``artifactFiles``)."""
    from fastapi.responses import FileResponse, Response

    def fail(status: int, code: str, message: str, **more: Any):
        return _error(status, code, message, page=False, **more)
    try:
        a = store.get(ident)
    except store.NotFound:
        return fail(404, "not_found", "the artifact is gone")
    if not store.shell_token_ok(ident, str(c.get("t") or "")):
        return fail(403, "not_found", "only the viewer's shell reads files")
    v = a.version(_version_of(a, n, c.get("version")))
    if not _declares(v, "files") or not v.files_dir:
        return fail(403, "not_found", "this version of the page doesn't declare files")
    folder = v.files_dir
    op = c.get("op")
    if op == "where":
        return _ok({"folder": folder, "name": os.path.basename(folder.rstrip("/\\")) or folder}, page=False)
    if not file_calls.allow(ident):
        return fail(429, "rate_limited", f"a page makes at most {FILES_MOST} file calls a minute", retryAfterMs=5000)
    bad = "a path is relative to the project's folder, with /, and no . or .. parts"
    p = files_path(c.get("path"))
    if p is None:
        return fail(400, "bad_request", bad)
    if not os.path.isdir(folder):
        return fail(404, "not_found", "the project's folder isn't there")
    real = _inside(folder, p)
    if real is None:
        return fail(400, "bad_request", bad)
    given = str(c.get("path") or "")
    if op == "list":
        cursor = str(c.get("cursor") or "")
        if cursor:
            cp = files_path(cursor)
            if cp is None or cp == "." or p != "." and not cp.startswith(p + "/"):
                return fail(400, "bad_request", "the cursor isn't one this folder's list gave")
        try:
            entries, nxt = files_list(folder, p, c.get("recursive") is True, cursor)
        except OSError:
            return fail(404, "not_found", f"no folder at {given}")
        out: dict[str, Any] = {"entries": entries}
        if nxt:
            out["cursor"] = nxt
        return _ok(out, page=False)
    if op not in ("read", "stat", "save"):
        return fail(400, "bad_request", "op is where, list, read, stat or save")
    if p == ".":
        return fail(400, "bad_request", "read takes a file's path" if op == "read" else
                    "a download is of a file, not a folder")
    if op != "read":
        ext = PurePosixPath(p.rstrip(". ")).suffix.lower()
        if ext in REFUSED_SAVES:
            return fail(400, "bad_request", f"an artifact doesn't save programs or scripts ({ext})")
    try:
        info = os.stat(real)
    except OSError:
        return fail(404, "not_found", f"no file at {given}")
    import stat as stat_
    if stat_.S_ISDIR(info.st_mode):
        return fail(400, "bad_request", f"{given} is a folder")
    if not stat_.S_ISREG(info.st_mode):
        return fail(404, "not_found", f"no file at {given}")
    if op == "read":
        off, length = c.get("offset", 0), c.get("length", FILES_READ)
        off = 0 if off is None else off
        length = FILES_READ if length is None else length
        if not all(isinstance(x, int) and not isinstance(x, bool) for x in (off, length)) or off < 0 or length < 0 \
                or length > FILES_READ:
            return fail(400, "bad_request", f"offset is 0 or more, length from 0 to {FILES_READ}")
        try:
            with open(real, "rb") as f:
                body = b""
                if off < info.st_size:
                    f.seek(off)
                    body = f.read(min(length, info.st_size - off))
                after = os.fstat(f.fileno())
        except OSError:
            return fail(503, "unavailable", "the file couldn't be read")
        if revision(after) != revision(info):
            return fail(409, "changed", "the file changed while it was read")
        return Response(body, media_type="application/octet-stream",
                        headers={**_headers(False), "X-OpenProgram-Size": str(info.st_size),
                                 "X-OpenProgram-Revision": revision(info)})
    if info.st_size > FILES_SAVED:
        return fail(413, "too_large", f"a download is at most {FILES_SAVED >> 20} MiB")
    name = PurePosixPath(p).name
    if op == "stat":
        return _ok({"name": name, "size": info.st_size, "revision": revision(info)}, page=False)
    if c.get("revision") and c.get("revision") != revision(info):
        return fail(409, "changed", "the file changed since the viewer was asked")
    return FileResponse(real, media_type="application/octet-stream", stat_result=info,
                        headers={**_headers(False), "X-OpenProgram-Revision": revision(info),
                                 "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")})


# What changed, as server-sent events (magpie ``artifactEvents``, ``artifactShellEvents``)

def _sse_headers() -> dict[str, str]:
    return {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Accel-Buffering": "no"}


async def page_changes(ident: str, n: int, newest: int, versions: bool) -> AsyncIterator[str]:
    """The page's events: the paths written in its store (``{"paths"}``, ``{}``
    for all), and, to a page that publishes itself, each newer version."""
    changes, stop = store.watch(ident)
    try:
        hello = "retry: 2000\n: OpenProgram\n\n"
        latest = store.get(ident).latest().n
        if versions and latest > newest:
            newest = latest
            hello += f'data: {{"version":{newest}}}\n\n'
        yield hello
        seen = store.db_stamp(ident)
        loop = asyncio.get_running_loop()
        beat_at = loop.time() + BEAT
        while True:
            line = ""
            try:
                change = await asyncio.wait_for(changes.get(), min(POLL, max(beat_at - loop.time(), 0.01)))
            except asyncio.TimeoutError:
                change = None
            if change is not None:
                if change.get("version"):
                    if not versions or change["version"] <= newest:
                        continue
                    newest = change["version"]
                    line = f'data: {{"version":{newest}}}\n\n'
                elif change.get("comments"):
                    continue
                elif "paths" not in change:
                    line = "data: {}\n\n"
                    try:
                        now = store.get(ident).latest().n
                    except store.NotFound:
                        return
                    if versions and now > newest:
                        newest = now
                        line += f'data: {{"version":{newest}}}\n\n'
                else:
                    seen = store.db_stamp(ident)
                    line = "data: " + json.dumps({"paths": change["paths"]}, ensure_ascii=False) + "\n\n"
            else:
                try:
                    now = store.get(ident).latest().n
                except store.NotFound:
                    return
                stamp = store.db_stamp(ident)
                if stamp != seen:
                    # another process wrote it
                    seen = stamp
                    line = "data: {}\n\n"
                if versions and now > newest:
                    newest = now
                    line += f'data: {{"version":{newest}}}\n\n'
                if not line and loop.time() >= beat_at:
                    line = ": beat\n\n"
            if line:
                beat_at = loop.time() + BEAT
                yield line
    finally:
        stop()


async def events(request: Any, ident: str, n: int):
    from fastapi.responses import StreamingResponse
    q = request.query_params
    a, refused = _open(ident, n, q.get("t"), "db", "artifact", "self")
    if refused:
        return refused
    newest = a.latest().n
    asked = q.get("v") or ""
    if asked.isdigit() and 0 < int(asked) < newest and n == 0 and a.version(int(asked)) is not None:
        newest = n = int(asked)
    caps = (a.version(n) or a.latest()).capabilities or {}
    versions = "artifact" in caps or "self" in caps
    return StreamingResponse(page_changes(ident, n, newest, versions), media_type="text/event-stream",
                             headers={**_sse_headers(), "Access-Control-Allow-Origin": "*"})


async def shell_changes(ident: str) -> AsyncIterator[str]:
    """The shell's events: ``{"comments": true}`` when the threads change,
    ``{"version": n}`` for each new version."""
    changes, stop = store.watch(ident)
    comments_line = 'data: {"comments":true}\n\n'
    try:
        yield "retry: 2000\n: OpenProgram\n\n"
        newest, stamp = store.get(ident).latest().n, comments.stamp(ident)
        loop = asyncio.get_running_loop()
        beat_at = loop.time() + BEAT
        while True:
            line = ""
            try:
                change = await asyncio.wait_for(changes.get(), min(POLL, max(beat_at - loop.time(), 0.01)))
            except asyncio.TimeoutError:
                change = None
            if change is not None:
                if change.get("comments"):
                    stamp = comments.stamp(ident)
                    line = comments_line
                elif change.get("version", 0) > newest:
                    newest = change["version"]
                    line = f'data: {{"version":{newest}}}\n\n'
                elif not change.get("version") and "paths" not in change:
                    line = comments_line
                    try:
                        now = store.get(ident).latest().n
                    except store.NotFound:
                        return
                    if now > newest:
                        newest = now
                        line += f'data: {{"version":{newest}}}\n\n'
            else:
                try:
                    now = store.get(ident).latest().n
                except store.NotFound:
                    return
                st = comments.stamp(ident)
                if st != stamp:
                    stamp = st
                    line = comments_line
                if now > newest:
                    newest = now
                    line += f'data: {{"version":{newest}}}\n\n'
                if not line and loop.time() >= beat_at:
                    line = ": beat\n\n"
            if line:
                beat_at = loop.time() + BEAT
                yield line
    finally:
        stop()


async def shell_events(request: Any, ident: str, n: int):
    from fastapi.responses import StreamingResponse
    if not store.shell_token_ok(ident, request.query_params.get("t") or ""):
        return _error(403, "not_granted", "this isn't the artifact's viewer", page=False)
    try:
        store.get(ident)
    except store.NotFound:
        return _error(404, "unavailable", "the artifact is gone", page=False)
    return StreamingResponse(shell_changes(ident), media_type="text/event-stream", headers=_sse_headers())


# The room's socket (artifact_room.py)

async def live(ws: Any, ref: str) -> None:
    """``<page>/_api/live?t=<token>``: the page's room (magpie ``artifactLive``)."""
    from . import artifact_room

    ident, n = ref_of(ref)
    ok = bool(ident) and ref == (f"{ident}@{n}" if n else ident) and _here(ws)
    a = None
    if ok and store.page_token_ok(ident, ws.query_params.get("t") or ""):
        try:
            a = store.get(ident)
        except store.NotFound:
            a = None
    v = a.version(n) if a is not None else None
    if v is None or not _declares(v, "room"):
        await ws.close(code=1008)
        return
    await ws.accept()
    await artifact_room.live(ws, ident, store.viewer_id() if _declares(v, "user") else None)


__all__ = ["API_DIR", "APP_ICON_SIZES", "BLOB_CSP", "PAGE_CSP", "api", "app_icon_png", "app_worker_js", "changed",
           "content_type", "events", "files_list", "files_path", "linked", "live", "manifest", "offline_page",
           "page_changes", "plain_of_markdown", "revision", "runtime_config", "serve", "served", "server_of",
           "shared_runtime", "shell_changes", "shell_csp", "shell_page", "whole", "with_runtime"]
