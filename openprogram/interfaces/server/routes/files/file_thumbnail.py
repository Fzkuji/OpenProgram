"""``GET /api/file-thumbnail?path=...`` — an Office file's first page as an image.

A reply's file card shows what a file holds before anyone opens it. A
browser can draw images, PDFs, pages and text itself, but not a Word,
PowerPoint or Excel file: the in-app ONLYOFFICE editor is an optional
730 MB install and far too heavy to boot for every card. The worker
draws the picture instead, in this order:

1. The picture the authoring app saved inside the file
   (``docProps/thumbnail.*`` in Office Open XML, ``Thumbnails/thumbnail.png``
   in OpenDocument) — sub-millisecond ZIP read, no subprocess.
2. macOS Quick Look (``qlmanage -t``) with a short bounded timeout.
3. LibreOffice headless fallback (``soffice --headless --convert-to png``).

Neither gives a picture → 404 (negative-cached per version so slow or
failing files never repeatedly occupy the renderer semaphore), and the
card shows only the file's name. Same root check as ``/api/file-raw``.
Pictures are kept in memory and under the state cache, keyed by the
file's path, size and modification time, with ETag revalidation.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import logging
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response

from openprogram.host._platform.filesystem import replace_file
from openprogram.host._platform.language import tr
from openprogram.state import attachments as _attach

from .limited_callers import refuse_outside_projects

_log = logging.getLogger(__name__)

#: Files the route draws: the formats the App's Office editor opens.
OFFICE_SUFFIXES = {".docx", ".pptx", ".xlsx", ".odt", ".odp", ".ods", ".doc", ".ppt", ".xls"}

#: Width of the drawn picture: sharp on a 440 px card at 2x.
_WIDTH = 1280
#: A renderer that takes longer than this is given up on.
_TIMEOUT_S = 5
#: Embedded pictures larger than this are not trusted as thumbnails.
_EMBEDDED_MAX_BYTES = 8 * 1024 * 1024

#: Bounded in-memory LRU for hot thumbnails and negative-cache TTL for missing/timed-out files.
_MEM_MAX_ENTRIES = 64
_MEM_MAX_BYTES = 16 * 1024 * 1024
_NEGATIVE_TTL_S = 300.0
_NEGATIVE_MAX_ENTRIES = 512

_cache_lock = threading.Lock()
_mem_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_mem_cache_bytes = 0
_negative_cache: OrderedDict[str, float] = OrderedDict()

#: At most two external subprocess renders at once: a transcript scrolled past
#: many decks must not start a Quick Look / LibreOffice process per card.
#: Disk/memory cache hits and sub-ms embedded ZIP thumbnails bypass this semaphore.
_renders = asyncio.Semaphore(2)


def _etag_matches(header_value: str, etag: str) -> bool:
    if not header_value:
        return False
    if header_value.strip() == "*":
        return True
    bare = etag.removeprefix("W/").strip()
    return any(item.strip().removeprefix("W/").strip() == bare for item in header_value.split(","))


def _cache_key(target: Path) -> str | None:
    try:
        st = target.stat()
    except OSError:
        return None
    return hashlib.sha256(f"{target}\0{st.st_size}\0{st.st_mtime_ns}".encode()).hexdigest()


def _mem_get(key: str) -> tuple[bytes, str] | None:
    with _cache_lock:
        found = _mem_cache.get(key)
        if found is not None:
            _mem_cache.move_to_end(key)
        return found


def _mem_put(key: str, picture: tuple[bytes, str]) -> None:
    global _mem_cache_bytes
    if len(picture[0]) > _MEM_MAX_BYTES:
        return
    with _cache_lock:
        prev = _mem_cache.pop(key, None)
        if prev is not None:
            _mem_cache_bytes -= len(prev[0])
        _mem_cache[key] = picture
        _mem_cache_bytes += len(picture[0])
        _negative_cache.pop(key, None)
        while (len(_mem_cache) > _MEM_MAX_ENTRIES or _mem_cache_bytes > _MEM_MAX_BYTES) and len(_mem_cache) > 1:
            _, dropped = _mem_cache.popitem(last=False)
            _mem_cache_bytes -= len(dropped[0])


def _is_negative_cached(key: str) -> bool:
    now = time.monotonic()
    with _cache_lock:
        expires = _negative_cache.get(key)
        if expires is None:
            return False
        if now >= expires:
            _negative_cache.pop(key, None)
            return False
        _negative_cache.move_to_end(key)
        return True


def _mark_negative(key: str) -> None:
    expires = time.monotonic() + _NEGATIVE_TTL_S
    with _cache_lock:
        _negative_cache[key] = expires
        _negative_cache.move_to_end(key)
        while len(_negative_cache) > _NEGATIVE_MAX_ENTRIES:
            _negative_cache.popitem(last=False)


def _disk_get(key: str) -> tuple[bytes, str] | None:
    folder = _cache_dir()
    for suffix, media_type in ((".png", "image/png"), (".jpeg", "image/jpeg")):
        cached = folder / f"{key}{suffix}"
        if cached.is_file():
            try:
                return cached.read_bytes(), media_type
            except OSError:
                break
    return None


def _persist_thumbnail(key: str, target: Path, picture: tuple[bytes, str]) -> None:
    _mem_put(key, picture)
    data, media_type = picture
    folder = _cache_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        cached = folder / f"{key}{'.png' if media_type == 'image/png' else '.jpeg'}"
        partial = cached.with_suffix(cached.suffix + ".part")
        partial.write_bytes(data)
        replace_file(partial, cached)
    except OSError:
        _log.debug("thumbnail cache write failed for %s", target, exc_info=True)


def _fast_thumbnail(target: Path, key: str) -> tuple[str, tuple[bytes, str] | None]:
    """Check in-memory cache, disk cache, negative cache, and embedded ZIP thumbnail without subprocesses.

    Returns ``("hit", picture)``, ``("negative", None)``, or ``("miss", None)``.
    """
    cached = _mem_get(key)
    if cached is not None:
        return "hit", cached
    disk = _disk_get(key)
    if disk is not None:
        _mem_put(key, disk)
        return "hit", disk
    if _is_negative_cached(key):
        return "negative", None
    embedded = _embedded(target)
    if embedded is not None:
        _persist_thumbnail(key, target, embedded)
        return "hit", embedded
    return "miss", None


def _render_external_thumbnail(target: Path, key: str) -> tuple[bytes, str] | None:
    """Invoke external renderers (Quick Look / LibreOffice) under the concurrency semaphore."""
    # Re-check caches in case a concurrent waiter already populated them.
    cached = _mem_get(key) or _disk_get(key)
    if cached is not None:
        _mem_put(key, cached)
        return cached
    if _is_negative_cached(key):
        return None
    picture = _quick_look(target) or _libreoffice_thumbnail(target)
    if picture is None:
        _mark_negative(key)
        return None
    _persist_thumbnail(key, target, picture)
    return picture


def _resolve_target(path: str, session_id: str) -> tuple[Path, str]:
    target = _attach.resolve_session_attachment(
        path, session_id or None,
        _attach.readable_roots(session_id or None),
        allow_missing=True,
    )
    if target is None:
        raise HTTPException(status_code=403, detail=tr("path not allowed", "不允许访问这个路径"))
    if not target.is_file():
        raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
    if target.suffix.lower() not in OFFICE_SUFFIXES:
        raise HTTPException(status_code=415, detail=tr("not an Office file", "不是 Office 文件"))
    key = _cache_key(target)
    if key is None:
        raise HTTPException(status_code=404, detail=tr("not a file", "不是文件"))
    return target, key


def register(app) -> None:
    @app.get("/api/file-thumbnail", dependencies=[Depends(refuse_outside_projects)])
    async def file_thumbnail(request: Request, path: str, session_id: str = ""):
        target, key = await asyncio.to_thread(_resolve_target, path, session_id)
        etag = f'"{key}"'
        base_headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "private, max-age=3600",
            "ETag": etag,
        }
        if _etag_matches(request.headers.get("if-none-match", ""), etag):
            return Response(status_code=304, headers=base_headers)
        state, picture = await asyncio.to_thread(_fast_thumbnail, target, key)
        if state == "negative":
            raise HTTPException(status_code=404, detail=tr("no preview", "没有预览"))
        if state == "miss":
            async with _renders:
                picture = await asyncio.to_thread(_render_external_thumbnail, target, key)
        if picture is None:
            raise HTTPException(status_code=404, detail=tr("no preview", "没有预览"))
        data, media_type = picture
        return Response(data, media_type=media_type, headers=base_headers)


def thumbnail(target: Path) -> tuple[bytes, str] | None:
    """The first page of ``target`` as (bytes, media type), drawn once
    per version of the file and then read from the cache."""
    key = _cache_key(target)
    if key is None:
        return None
    state, picture = _fast_thumbnail(target, key)
    if state == "hit":
        return picture
    if state == "negative":
        return None
    return _render_external_thumbnail(target, key)


def _cache_dir() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "cache" / "file-thumbnails"


def _quick_look(target: Path) -> tuple[bytes, str] | None:
    """macOS Quick Look's picture of the file's first page."""
    if sys.platform != "darwin":
        return None
    qlmanage = shutil.which("qlmanage") or "/usr/bin/qlmanage"
    if not Path(qlmanage).is_file():
        return None
    with tempfile.TemporaryDirectory(prefix="openprogram-thumb-") as out:
        try:
            subprocess.run(
                [qlmanage, "-t", "-s", str(_WIDTH), "-o", out, str(target)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=_TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            _log.debug("Quick Look failed for %s", target, exc_info=True)
            return None
        drawn = next(Path(out).glob("*.png"), None)
        if drawn is None:
            return None
        try:
            data = drawn.read_bytes()
        except OSError:
            return None
    return (data, "image/png") if data.startswith(b"\x89PNG") else None


def _embedded(target: Path) -> tuple[bytes, str] | None:
    """The picture the authoring app saved inside an Office Open XML or
    OpenDocument file, when it is a PNG or JPEG."""
    try:
        with zipfile.ZipFile(target) as archive:
            names = {info.filename.lower(): info for info in archive.infolist()}
            for name in ("docprops/thumbnail.png", "docprops/thumbnail.jpeg",
                         "docprops/thumbnail.jpg", "thumbnails/thumbnail.png"):
                info = names.get(name)
                if info is None or info.file_size > _EMBEDDED_MAX_BYTES:
                    continue
                data = archive.read(info)
                if data.startswith(b"\x89PNG"):
                    return data, "image/png"
                if data.startswith(b"\xff\xd8"):
                    return data, "image/jpeg"
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError):
        return None
    return None


def _libreoffice_thumbnail(target: Path) -> tuple[bytes, str] | None:
    """Cross-platform fallback via LibreOffice headless conversion to PNG."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return None
    from openprogram.host._platform.process_ownership import no_window_creation_flags

    with tempfile.TemporaryDirectory(prefix="openprogram-thumb-") as out:
        try:
            subprocess.run(
                [soffice, "--headless", "--convert-to", "png", "--outdir", out, str(target)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_TIMEOUT_S,
                check=False,
                creationflags=no_window_creation_flags(),
            )
        except (OSError, subprocess.SubprocessError):
            _log.debug("LibreOffice thumbnail failed for %s", target, exc_info=True)
            return None
        drawn = next(Path(out).glob("*.png"), None)
        if drawn is None:
            return None
        try:
            data = drawn.read_bytes()
        except OSError:
            return None
    return (data, "image/png") if data.startswith(b"\x89PNG") else None
