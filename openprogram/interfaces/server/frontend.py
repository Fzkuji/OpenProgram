"""Serve the Next.js static export (``apps/web/out/``) from the worker itself.

Single-port architecture (docs/reference/design/cli/single-port.html): the
FastAPI backend is the sole origin. ``mount_frontend`` registers, LAST in
``create_app()``, a catch-all GET that serves files from ``apps/web/out/`` and
falls back to the SPA shell for client-routed paths — so every /api, /ws,
/docs, /files route registered before it always wins.

``ensure_frontend_built`` is the build gate: called by the worker at
startup, it rebuilds ``out/`` with ``npx next build`` when it is missing
or older than the ``web/`` sources. Node is a build-time dependency only;
a machine with a prebuilt ``out/`` never needs npm.

``export_id`` names the export on disk; pages compare it on every WebSocket
connect, and ``watch_frontend`` reports when an update replaces it under the
running worker, so open pages change over. Until a page does, the scripts it
still asks for come from the version it was loaded from.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import os
import shutil
import stat as stat_mod
import subprocess
import threading
from pathlib import Path

from starlette.requests import Request

from openprogram.host._platform.filesystem import register_web_media_types
from openprogram.operations.worker.startup_log import worker_print

def web_dir() -> Path:
    """Repo-root ``apps/web`` directory for a source checkout."""
    # openprogram/interfaces/server/frontend.py → repo_root/apps/web
    return Path(__file__).resolve().parents[3] / "apps" / "web"


def packaged_out_dir() -> Path:
    """Static export installed as package data, in the version being served."""
    from openprogram.host._platform.served_version import package_dir

    return package_dir() / "interfaces" / "server" / "_frontend"


def repo_out_dir() -> Path:
    return web_dir() / "out"


def out_dir() -> Path:
    """Use package data outside a source checkout; keep source builds live."""
    bundled = packaged_out_dir()
    if (bundled / "index.html").is_file() and not (web_dir() / "package.json").is_file():
        return bundled
    return repo_out_dir()


_export_id_cache: tuple[tuple, str] | None = None


def export_id() -> str:
    """Identity of the served export; empty while none is in place.

    It is the content of ``chat.html``, which names the build and its scripts:
    a version whose pages are the same ones gives the same id, and no page
    reloads for it.
    """
    global _export_id_cache
    page = out_dir() / "chat.html"
    try:
        stat = page.stat()
        key = (str(page), stat.st_ino, stat.st_mtime_ns, stat.st_size)
        cached = _export_id_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        identity = hashlib.sha256(page.read_bytes()).hexdigest()[:32]
    except OSError:
        return ""
    _export_id_cache = (key, identity)
    return identity


def _present_export() -> str:
    """``export_id`` after taking over a version that changed only files read from disk."""
    from openprogram.operations.self_update.versions import takeover

    taken = takeover.follow()
    if taken is not None:
        worker_print(f"web: serving version {taken} without a restart")
    return export_id()


#: The files that say which export is served changed.
_EXPORT_TOPIC = "web.export"
_EXPORT_RESYNC_SECONDS = 300.0


def _follow_export(followed: dict) -> None:
    """Watch what names the served export: its page, its folder, which a build replaces as a
    whole, and the version in use."""
    from openprogram.host._platform import changes, served_version
    from openprogram.state.paths import in_state_dir

    out, runtime = out_dir(), served_version.running()
    wanted = {out / "chat.html", out}
    if runtime is not None:
        wanted.add(runtime.layout.pointer)
    for path in wanted - followed.keys():
        followed[path] = changes.watch(path.parent, _EXPORT_TOPIC, names={path.name},
                                       movable=not in_state_dir(path.parent))
    for path in followed.keys() - wanted:
        followed.pop(path).close()


async def watch_frontend(stop: asyncio.Event, on_change, *, interval: float = 2.0) -> None:
    """Call ``on_change(export_id)`` each time the served export is replaced, so open pages change over.

    File events say when to look. It looks every ``interval`` without them.
    """
    from openprogram.host._platform import changes

    loop = asyncio.get_running_loop()
    changed, followed = asyncio.Event(), {}

    def poke(_keys: tuple[str, ...]) -> None:
        with suppress(RuntimeError):  # the loop is closing
            loop.call_soon_threadsafe(changed.set)

    unsubscribe = changes.subscribe(_EXPORT_TOPIC, poke)
    ended = asyncio.create_task(stop.wait())
    try:
        last = await asyncio.to_thread(export_id)
        while not stop.is_set():
            changed.clear()
            await asyncio.to_thread(_follow_export, followed)
            current = await asyncio.to_thread(_present_export)
            if current:  # Else mid-swap: keep comparing against the last complete export.
                if last and current != last:
                    on_change(current)
                last = current
            announced = changes.file_events_available()
            news = asyncio.create_task(changed.wait())
            await asyncio.wait({ended, news}, timeout=_EXPORT_RESYNC_SECONDS if announced else interval,
                               return_when=asyncio.FIRST_COMPLETED)
            news.cancel()
    finally:
        ended.cancel()
        unsubscribe()
        for entry in followed.values():
            entry.close()


# --- build gate -------------------------------------------------------------

# Source roots whose newest mtime invalidates the export.
_SOURCE_ROOTS = ("app", "components", "lib", "public", "package.json")

_PRECOMPRESSED_MEDIA_TYPES = frozenset({
    "application/font-sfnt",
    "application/gzip",
    "application/pdf",
    "application/wasm",
    "application/x-7z-compressed",
    "application/x-gzip",
    "application/x-rar-compressed",
    "application/zip",
    "font/collection",
    "font/otf",
    "font/ttf",
    "font/woff",
    "font/woff2",
    "image/avif",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/x-icon",
})


def _is_precompressed_media_type(value: str) -> bool:
    media_type = value.partition(";")[0].strip().lower()
    return (
        media_type in _PRECOMPRESSED_MEDIA_TYPES
        or media_type.startswith(("audio/", "video/"))
    )


def _accepts(value: str, wanted: str) -> bool:
    """Whether an ``Accept-Encoding`` takes a coding; naming it has precedence over ``*``."""
    explicit: list[float] = []
    wildcard: list[float] = []
    for member in value.split(","):
        parts = [part.strip() for part in member.split(";")]
        coding = parts[0].lower()
        if coding not in {wanted, "*"}:
            continue
        quality = 1.0
        for parameter in parts[1:]:
            name, separator, raw = parameter.partition("=")
            if separator and name.strip().lower() == "q":
                try:
                    quality = float(raw.strip())
                except ValueError:
                    quality = 0.0
                if not 0.0 <= quality <= 1.0:
                    quality = 0.0
                break
        (explicit if coding == wanted else wildcard).append(quality)
    selected = explicit if explicit else wildcard
    return bool(selected and max(selected) > 0.0)


#: The compressed files a build leaves beside the export's own, in the order they are
#: preferred (apps/web/scripts/runtime/compress-static.mjs).
_STORED_CODINGS = (("br", ".br"), ("gzip", ".gz"))
#: Pages are not among them: the content security policy names a page's scripts by
#: their hashes and is made from the page's text on its way out (``owner_auth``).
_STORED_FOR = frozenset({".js", ".css", ".json", ".svg"})


def _stored_encoding(path: Path, accepted: str) -> tuple[Path, os.stat_result, str] | None:
    """The compressed file to send in place of ``path``, or None when there is none the client takes."""
    if path.suffix.lower() not in _STORED_FOR:
        return None
    for coding, suffix in _STORED_CODINGS:
        if _accepts(accepted, coding):
            stored = path.with_name(path.name + suffix)
            with suppress(OSError):
                return stored, stored.stat(), coding
    return None


def _scandir_max_mtime(path: Path) -> float:
    newest = 0.0
    stack = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            mtime = entry.stat(follow_symlinks=False).st_mtime
                            if mtime > newest:
                                newest = mtime
                    except OSError:
                        continue
        except OSError:
            continue
    return newest


def _newest_source_mtime(wd: Path) -> float:
    newest = 0.0
    for name in _SOURCE_ROOTS:
        p = wd / name
        try:
            st = p.stat()
        except OSError:
            continue
        if p.is_file():
            if st.st_mtime > newest:
                newest = st.st_mtime
        elif p.is_dir():
            sub = _scandir_max_mtime(p)
            if sub > newest:
                newest = sub
    return newest


def _run(cmd: list[str], wd: Path, what: str) -> None:
    from openprogram.host._platform.terminal import node_tool_cmd
    r = subprocess.run(
        node_tool_cmd(cmd), cwd=str(wd), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if r.returncode != 0:
        tail = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()[-2000:]
        raise RuntimeError(f"{what} failed (rc={r.returncode}):\n{tail}")


def ensure_frontend_built() -> None:
    """Build ``apps/web/out/`` if missing or stale. Raises on build failure.

    Freshness contract: ``out/index.html`` exists (export completed) and
    is no older than the newest file under app/, components/, lib/, public/
    or package.json. No BUILD_ID dance — the export has no server process
    caching manifests, files on disk are the whole truth.
    """
    wd = web_dir()
    marker = out_dir() / "index.html"
    if wd.exists():
        stale = (
            not marker.exists()
            or marker.stat().st_mtime < _newest_source_mtime(wd)
        )
    else:
        stale = False  # installed package without sources — serve what's there
    if not stale:
        if not marker.exists():
            raise RuntimeError(
                f"frontend export not found at {out_dir()} and web/ sources "
                "are unavailable — reinstall with a prebuilt apps/web/out/."
            )
        return

    if shutil.which("npm") is None:
        if marker.exists():
            worker_print("web: npm not found — serving existing (stale) apps/web/out/")
            return
        raise RuntimeError(
            f"frontend export missing at {out_dir()} and npm is not in PATH. "
            "Install Node.js (build-time only) or ship a prebuilt apps/web/out/."
        )

    repo_root = wd.parents[1]
    worker_print("web: verifying npm workspace deps…")
    _run(["npm", "install", "--silent"], repo_root, "npm install")
    worker_print("web: building frontend export (npm workspace build)…")
    _run(
        ["npm", "run", "build", "--workspace", "apps/web"],
        repo_root,
        "npm workspace build",
    )
    if not marker.exists():
        raise RuntimeError(f"next build succeeded but {marker} was not produced")
    worker_print("web: frontend export ready")


# --- serving ----------------------------------------------------------------


#: Files whose names are the hashes of their contents.
PAGE_FILES = "/_next/static/"


class PageFileMiddleware:
    """Answer a page's content-hashed files without the layers and routes behind it.

    It belongs directly behind the owner check, which decides who may ask for
    them. ``mount_frontend`` provides the answer, in ``app.state.page_file``.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if (scope["type"] == "http" and scope["path"].startswith(PAGE_FILES)
                and scope["method"] in ("GET", "HEAD")):
            answer = getattr(scope["app"].state, "page_file", None)
            if answer is not None:
                await answer(scope, receive, send)
                return
        await self.app(scope, receive, send)


def mount_frontend(app) -> None:
    """Register static serving + SPA fallback. Call LAST in create_app()."""
    from collections import OrderedDict
    import mimetypes

    from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
    from openprogram.interfaces.server.owner_auth import is_local_office_host_request
    from openprogram.interfaces.server.ws_protocol import crosses_a_network
    from starlette.datastructures import Headers
    from starlette.middleware.gzip import (
        GZipMiddleware,
        GZipResponder,
        IdentityResponder,
    )

    class _MimeAwareGZipResponder(GZipResponder):
        async def send_with_compression(self, message) -> None:  # noqa: ANN001
            if message["type"] == "http.response.start":
                headers = Headers(raw=message["headers"])
                if _is_precompressed_media_type(headers.get("content-type", "")):
                    self.initial_message = message
                    self.content_encoding_set = "content-encoding" in headers
                    self.content_type_is_excluded = True
                    return
            await super().send_with_compression(message)

    class _MimeAwareGZipMiddleware(GZipMiddleware):
        async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
            if scope["type"] != "http" or (scope.get("path") or "").startswith("/_next/static/"):
                await self.app(scope, receive, send)
                return
            if not crosses_a_network(scope) or is_local_office_host_request(scope):
                await self.app(scope, receive, send)
                return
            headers = Headers(scope=scope)
            if _accepts(headers.get("Accept-Encoding", ""), "gzip"):
                responder = _MimeAwareGZipResponder(
                    self.app,
                    self.minimum_size,
                    compresslevel=self.compresslevel,
                )
            else:
                responder = IdentityResponder(self.app, self.minimum_size)
            await responder(scope, receive, send)

    app.add_middleware(_MimeAwareGZipMiddleware, minimum_size=500, compresslevel=1)

    # The served export's folder, per version taken over while running.
    _roots: dict[Path, tuple[Path, Path]] = {}

    def _root() -> tuple[Path, Path]:
        packaged = packaged_out_dir()
        known = _roots.get(packaged)
        if known is None:
            out = out_dir()
            known = _roots[packaged] = (out, out.resolve())
        return known

    _root()

    register_web_media_types()
    _cache_max_file_bytes = 4 * 1024 * 1024
    _cache_max_entries = 384
    _cache_max_total_bytes = 32 * 1024 * 1024
    _static_cache: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
    _static_cache_bytes = 0
    _path_cache_lock = threading.Lock()
    _path_cache: OrderedDict[tuple[Path, str], Path] = OrderedDict()
    _path_cache_max = 512

    def _file_headers(path: Path) -> dict[str, str]:
        if path.suffix == ".html":
            return {"Cache-Control": "no-cache"}
        posix = path.as_posix()
        if "/_next/static/" in posix:
            # Content-hashed filenames — safe to cache forever.
            return {"Cache-Control": "public, max-age=31536000, immutable"}
        if "/document-assets/pdfjs/" in posix or "/document-assets/licenses/" in posix:
            # Pinned vendor PDF.js runtime, cmaps, WASM decoders and licenses.
            return {"Cache-Control": "public, max-age=86400"}
        return {"Cache-Control": "no-cache"}

    def _stat_reg(path: Path) -> os.stat_result | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return st if stat_mod.S_ISREG(st.st_mode) else None

    def _from_another_version(rel: str) -> tuple[Path | None, os.stat_result | None]:
        """A script of a page that was loaded before an update; its name is its content's hash."""
        from openprogram.operations.self_update.versions import takeover

        for export in takeover.other_exports():
            candidate = export / rel
            st = _stat_reg(candidate)
            if st is not None and candidate.resolve().is_relative_to(export.resolve()):
                return candidate, st
        return None, None

    def _spa_fallback_path(out: Path, rel: str) -> tuple[Path | None, os.stat_result | None]:
        # /skills/foo → skills.html, /settings/providers/x →
        # settings/providers.html … nearest ancestor page, then the chat
        # shell (the app's home), then the export root.
        parts = [p for p in rel.split("/") if p]
        while parts:
            candidate = out / ("/".join(parts) + ".html")
            st = _stat_reg(candidate)
            if st is not None:
                return candidate, st
            parts.pop()
        for name in ("chat.html", "index.html"):
            candidate = out / name
            st = _stat_reg(candidate)
            if st is not None:
                return candidate, st
        return None, None

    def _resolve_target_sync(rel: str) -> tuple[Path | None, os.stat_result | None]:
        out, out_resolved = _root()
        key = (out, rel)
        with _path_cache_lock:
            cached = _path_cache.get(key)
            if cached is not None:
                _path_cache.move_to_end(key)
        if cached is not None:
            st = _stat_reg(cached)
            if st is not None:
                return cached, st
            with _path_cache_lock:
                _path_cache.pop(key, None)

        target = (out / rel) if rel else (out / "index.html")
        try:
            resolved = target.resolve()
            resolved.relative_to(out_resolved)  # path-traversal guard
        except (OSError, ValueError):
            return _spa_fallback_path(out, "")

        def _cache_hit(path: Path, st: os.stat_result) -> tuple[Path, os.stat_result]:
            with _path_cache_lock:
                _path_cache[key] = path
                _path_cache.move_to_end(key)
                while len(_path_cache) > _path_cache_max:
                    _path_cache.popitem(last=False)
            return path, st

        try:
            st = os.stat(resolved)
        except OSError:
            st = None
        if st is not None:
            if stat_mod.S_ISREG(st.st_mode):
                return _cache_hit(resolved, st)
            if stat_mod.S_ISDIR(st.st_mode):
                idx = resolved / "index.html"
                idx_st = _stat_reg(idx)
                if idx_st is not None:
                    return _cache_hit(idx, idx_st)
        if rel.startswith("_next/static/"):
            other, other_st = _from_another_version(rel)
            # Never the app's page in place of a script: the page that asked would run it.
            return _cache_hit(other, other_st) if other is not None else (None, None)
        # extensionless page path → its exported .html
        if not resolved.suffix:
            html = resolved.with_suffix(".html")
            html_st = _stat_reg(html)
            if html_st is not None:
                return _cache_hit(html, html_st)
        return _spa_fallback_path(out, rel)

    def _etag_matches(header_value: str, etag: str) -> bool:
        if not header_value:
            return False
        if header_value.strip() == "*":
            return True
        bare = etag.removeprefix("W/").strip()
        return any(item.strip().removeprefix("W/").strip() == bare for item in header_value.split(","))

    async def _file_response(
        path: Path,
        request: Request | None = None,
        *,
        stat: os.stat_result | None = None,
    ):
        nonlocal _static_cache_bytes
        headers = _file_headers(path)
        media_type = mimetypes.guess_type(str(path))[0]
        posix = path.as_posix()
        cacheable_static = (
            "/_next/static/" in posix
            or "/document-assets/pdfjs/" in posix
            or "/document-assets/licenses/" in posix
        )
        if request is not None and crosses_a_network(request.scope):
            stored = await asyncio.to_thread(_stored_encoding, path, request.headers.get("Accept-Encoding", ""))
            if stored is not None:
                path, stat, coding = stored
                headers = {**headers, "Content-Encoding": coding, "Vary": "Accept-Encoding"}
        if request is not None and request.method in ("GET", "HEAD") and cacheable_static:
            if stat is None:
                try:
                    stat = await asyncio.to_thread(path.stat)
                except OSError:
                    stat = None
            if stat is not None and 0 < stat.st_size <= _cache_max_file_bytes:
                etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
                headers = {**headers, "ETag": etag}
                if _etag_matches(request.headers.get("if-none-match", ""), etag):
                    return Response(status_code=304, headers=headers)
                if request.method == "HEAD":
                    return Response(
                        status_code=200,
                        media_type=media_type or "application/octet-stream",
                        headers={**headers, "Content-Length": str(stat.st_size)},
                    )
                key = (str(path), stat.st_mtime_ns, stat.st_size)
                payload = _static_cache.get(key)
                if payload is not None:
                    _static_cache.move_to_end(key)
                else:
                    payload = await asyncio.to_thread(path.read_bytes)
                    _static_cache[key] = payload
                    _static_cache_bytes += len(payload)
                    while (
                        len(_static_cache) > _cache_max_entries
                        or _static_cache_bytes > _cache_max_total_bytes
                    ) and len(_static_cache) > 1:
                        _, dropped = _static_cache.popitem(last=False)
                        _static_cache_bytes -= len(dropped)
                return Response(content=payload, media_type=media_type or "application/octet-stream", headers=headers)
        return FileResponse(path, headers=headers, media_type=media_type, stat_result=stat)

    async def _serve_static(asset: str, request: Request):  # noqa: ANN202
        return await _serve_frontend(f"_next/static/{asset}", request)

    # HEAD as well as GET: Next.js <Link> prefetch probes page routes with
    # HEAD, and a GET-only catch-all answered every probe with 405.
    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def _serve_frontend(full_path: str, request: Request):  # noqa: ANN202
        rel = full_path.strip("/")
        # "/" is only a way into the chat. An HTTP redirect keeps the
        # address's fragment (a sign-in #token=…), and no page of the app
        # loads, hydrates and then moves away from an empty "/".
        if not rel:
            query = request.url.query
            return RedirectResponse("/chat" + (f"?{query}" if query else ""), status_code=307)
        # Machine prefixes never fall back to HTML: an unregistered
        # /api/... (typo'd fetch, removed endpoint) must 404, not return
        # the SPA shell with a 200.
        if rel.split("/", 1)[0] in ("api", "ws", "files"):
            return PlainTextResponse("not found", status_code=404)
        path, st = await asyncio.to_thread(_resolve_target_sync, rel)
        if path is None and rel.startswith("_next/static/"):
            return PlainTextResponse("not found", status_code=404)
        if path is None:
            return PlainTextResponse(
                "frontend not built — run `npx next build` in web/ or restart the worker",
                status_code=503,
            )
        return await _file_response(path, request, stat=st)

    # A page asks for each of its scripts and styles, and every API route
    # (about 600) was compared with each of those paths, on the event loop.
    # No API route starts like this, so these are looked for first.
    app.add_api_route("/_next/static/{asset:path}", _serve_static, methods=["GET", "HEAD"], include_in_schema=False)
    routes = app.router.routes
    page_file_route = routes.pop()
    routes.insert(0, page_file_route)

    async def _page_file(scope, receive, send) -> None:
        scope["route"] = page_file_route  # what the performance log and the metrics name it by
        request = Request(scope, receive)
        response = await _serve_static(scope["path"][len(PAGE_FILES):], request)
        await response(scope, receive, send)

    app.state.page_file = _page_file
