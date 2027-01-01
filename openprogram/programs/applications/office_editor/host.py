"""The isolated local Office host: fixed, manifest-bound resources and availability."""
from __future__ import annotations

import asyncio
import hashlib
import base64
import json
import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

# starlette, not fastapi.responses: the same classes without importing the whole of FastAPI
# (0.05 s) into every process that loads the Programs.
from starlette.responses import Response, StreamingResponse

from openprogram.host._platform.filesystem import O_BINARY, filesystem_path, register_web_media_types
from openprogram.host.security.backend_endpoint import OwnerAuthError, canonicalize_origin, is_loopback_host

from .assets import (
    OFFICE_PATCH_SHA256, OfficeAssetPack, _MANIFEST,
    _safe_relative, _contained_file, prepared_office_cache,
    validate_prepared_office_pack,
)


_HOST_RE = re.compile(r"^host-([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)\.office\.localhost$")
#: The plugin that tells what is selected in the editor (``selection/``). The pack is a fixed download, so its files are
#: served beside it on the same origin; the editor's service worker lets ``/internal/`` pass.
SELECTION_PLUGIN = "asc.{7C1D0E52-3B6A-4E0B-9C55-2D5D1F6B8A31}"
_SELECTION_PATH = "internal/openprogram-selection/"
_SELECTION_FILES = {_SELECTION_PATH + name: Path(__file__).with_name("selection") / name
                    for name in ("config.json", "index.html", "selection.js")}
_INLINE_SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_INLINE_HANDLER_RE = re.compile(r"\son[a-z]+\s*=\s*([\"'])(.*?)\1", re.IGNORECASE | re.DOTALL)
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
#: Hot in-memory cache for verified Office pack assets (holds x2t.wasm.br + sdk-all.js.br + host scripts).
_BODY_CACHE_MAX_FILE_BYTES = 8 * 1024 * 1024
_BODY_CACHE_MAX_TOTAL_BYTES = 24 * 1024 * 1024


def load_installed_office_pack() -> OfficeAssetPack:
    root = prepared_office_cache()
    try:
        # Full SHA-256 verification runs at install time; at runtime, validate the
        # signed manifest + sizes + bootstrap files eagerly and verify each
        # larger asset's SHA-256 once on first serve before sending any bytes.
        return validate_prepared_office_pack(root, verify_contents=False)
    except (OSError, ValueError):
        return OfficeAssetPack.unavailable_pack(root, "verified Office resources unavailable")


def _host_session(scope, port: int) -> str | None:
    if not is_loopback_host(str((scope.get("client") or ("",))[0])):
        return None
    if not _HOST_RE.fullmatch(_host_without_port(scope)):
        return None
    host = _one_host(scope)
    if host is None or host[1] != str(port):
        return None
    return _HOST_RE.fullmatch(host[0]).group(1)  # type: ignore[union-attr]


def _one_host(scope) -> tuple[str, str] | None:
    values = [value.decode("latin-1") for key, value in scope.get("headers", []) if key.lower() == b"host"]
    if len(values) != 1 or ":" not in values[0]:
        return None
    hostname, port = values[0].rsplit(":", 1)
    return hostname, port


def _host_without_port(scope) -> str:
    value = _one_host(scope)
    return value[0] if value else ""


def is_office_host(scope, port: int) -> bool:
    return _host_session(scope, port) is not None


def _scope_header(scope, name: bytes) -> str:
    for key, value in scope.get("headers", ()):
        if key.lower() == name:
            return value.decode("latin-1")
    return ""


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    target = etag.removeprefix("W/").strip()
    return any(
        token.strip().removeprefix("W/").strip() == target
        for token in if_none_match.split(",")
    )


def _parse_single_range(range_header: str, size: int) -> tuple[int, int] | None:
    """Return inclusive ``(start, end)`` for a valid single byte range, or ``None`` if unsatisfiable."""
    match = _RANGE_RE.fullmatch(range_header.replace(" ", ""))
    if match is None or size <= 0:
        return None
    raw_start, raw_end = match.groups()
    if not raw_start and not raw_end:
        return None
    if not raw_start:
        suffix = int(raw_end)
        if suffix <= 0:
            return None
        return max(size - suffix, 0), size - 1
    start = int(raw_start)
    end = size - 1 if not raw_end else min(int(raw_end), size - 1)
    if start < 0 or start >= size or end < start:
        return None
    return start, end


def _cached_csp(pack: OfficeAssetPack, relative: str, target: Path, frame_ancestors: str) -> str:
    key = (relative, frame_ancestors)
    cached = pack._csp_cache.get(key)
    if cached is not None:
        return cached
    csp = _asset_csp(target, frame_ancestors)
    pack._csp_cache[key] = csp
    return csp


def _prepare_asset(
    pack: OfficeAssetPack,
    relative: str,
    frame_ancestors: str,
    if_none_match: str,
    range_header: str,
    is_head: bool,
) -> tuple[int, dict[str, str], bytes | int | None, tuple[int, int] | None]:
    """Open/verify an Office asset off the event loop.

    Always serves the exact verified manifest entry (never substituting sibling
    ``.br`` files, which in upstream packs can be stale relative to patched HTML
    and JS entries and break inline-script CSP hashes).

    Returns ``(status, headers, payload_or_fd, byte_range)``.
    """
    target = pack.resolved_paths.get(relative)
    if target is None:
        target = _contained_file(pack.root, relative)
        if target is None:
            return 503, {}, None, None
    expected = pack.assets[relative]
    expected_stat = (expected[0], expected[2], expected[3])
    etag = f'"{expected[1]}"'

    csp = _cached_csp(pack, relative, target, frame_ancestors)
    headers: dict[str, str] = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": csp,
        "ETag": etag,
        "Accept-Ranges": "bytes",
    }

    # Hot in-memory cache hit: still verify on-disk stat so tampering returns 503 immediately.
    if not range_header:
        with pack._verify_lock:
            cached = pack._body_cache.get(relative)
            if cached is not None:
                pack._body_cache.move_to_end(relative)
        if cached is not None:
            try:
                st = os.stat(filesystem_path(target))
            except OSError:
                return 503, {}, None, None
            if (st.st_size, st.st_mtime_ns, st.st_ino) != expected_stat:
                with pack._verify_lock:
                    removed = pack._body_cache.pop(relative, None)
                    if removed is not None:
                        pack._body_cache_bytes -= len(removed[1])
                return 503, {}, None, None
            if _etag_matches(if_none_match, etag):
                return 304, headers, b"", None
            headers["Content-Type"] = _media_type(target)
            headers["Content-Length"] = str(expected[0])
            return 200, headers, b"" if is_head else cached[1], None

    try:
        fd = os.open(filesystem_path(target), os.O_RDONLY | O_BINARY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return 503, {}, None, None
    try:
        st = os.fstat(fd)
        if (st.st_size, st.st_mtime_ns, st.st_ino) != expected_stat:
            os.close(fd)
            return 503, {}, None, None
        if not pack.ensure_verified(relative, fd, expected[1]):
            os.close(fd)
            return 503, {}, None, None
    except OSError:
        os.close(fd)
        return 503, {}, None, None

    if _etag_matches(if_none_match, etag) and not range_header:
        os.close(fd)
        return 304, headers, b"", None

    headers["Content-Type"] = _media_type(target)

    if range_header:
        byte_range = _parse_single_range(range_header, st.st_size)
        if byte_range is None:
            os.close(fd)
            headers["Content-Range"] = f"bytes */{st.st_size}"
            return 416, headers, b"", None
        start, end = byte_range
        headers["Content-Range"] = f"bytes {start}-{end}/{st.st_size}"
        headers["Content-Length"] = str(end - start + 1)
        if is_head:
            os.close(fd)
            return 206, headers, b"", None
        return 206, headers, fd, byte_range

    headers["Content-Length"] = str(st.st_size)
    if is_head:
        os.close(fd)
        return 200, headers, b"", None

    # Populate bounded in-memory cache for frequently served small/medium assets (HTML, JS, CSS, JSON, fonts).
    if 0 < st.st_size <= _BODY_CACHE_MAX_FILE_BYTES and relative != "npm/public-api.js":
        try:
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
        finally:
            os.close(fd)
        with pack._verify_lock:
            previous = pack._body_cache.pop(relative, None)
            if previous is not None:
                pack._body_cache_bytes -= len(previous[1])
            pack._body_cache[relative] = (expected_stat, data)
            pack._body_cache_bytes += len(data)
            while pack._body_cache_bytes > _BODY_CACHE_MAX_TOTAL_BYTES and len(pack._body_cache) > 1:
                _, dropped = pack._body_cache.popitem(last=False)
                pack._body_cache_bytes -= len(dropped[1])
        return 200, headers, data, None

    return 200, headers, fd, None


async def serve_asset(scope, receive, send, pack: OfficeAssetPack, port: int, frame_ancestors: str) -> None:
    if scope.get("type") != "http" or scope.get("method") not in {"GET", "HEAD"}:
        await _send_error(send, 405, "office_asset_method_rejected")
        return
    if not pack.available:
        await _send_error(send, 503, "office_assets_unavailable")
        return
    relative = str(scope.get("path") or "").lstrip("/")
    try:
        relative = _safe_relative(relative)
    except ValueError:
        await _send_error(send, 404, "office_asset_not_found")
        return
    if relative in _SELECTION_FILES:
        await (await asyncio.to_thread(_selection_file, _SELECTION_FILES[relative], frame_ancestors))(scope, receive, send)
        return
    if relative not in pack.assets:
        if relative == _MANIFEST:
            return_response = Response(pack.manifest_bytes, media_type="application/json", headers={
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            })
            await return_response(scope, receive, send)
            return
        await _send_error(send, 404, "office_asset_not_found")
        return

    range_header = _scope_header(scope, b"range")
    if_none_match = _scope_header(scope, b"if-none-match")
    is_head = scope.get("method") == "HEAD"

    status, headers, payload, byte_range = await asyncio.to_thread(
        _prepare_asset,
        pack, relative, frame_ancestors,
        if_none_match, range_header, is_head,
    )
    if status == 503:
        await _send_error(send, 503, "office_asset_changed")
        return
    if isinstance(payload, bytes):
        await Response(payload, status_code=status, headers=headers)(scope, receive, send)
        return

    fd = payload
    assert isinstance(fd, int)
    stream_chunk = 4 * 1024 * 1024

    async def body():
        try:
            if byte_range is not None:
                start, end = byte_range
                remaining = end - start + 1
                await asyncio.to_thread(os.lseek, fd, start, os.SEEK_SET)
                while remaining > 0:
                    chunk = await asyncio.to_thread(os.read, fd, min(stream_chunk, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
            else:
                while True:
                    chunk = await asyncio.to_thread(os.read, fd, stream_chunk)
                    if not chunk:
                        break
                    yield chunk
        finally:
            os.close(fd)

    await StreamingResponse(body(), status_code=status, headers=headers)(scope, receive, send)


def _selection_file(path: Path, frame_ancestors: str) -> Response:
    return Response(path.read_bytes(), headers={
        "Content-Type": _media_type(path), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", "Content-Security-Policy": _asset_csp(path, frame_ancestors),
    })


def _media_type(path: Path) -> str:
    if path.suffix.lower() == ".wasm":
        return "application/wasm"
    register_web_media_types()
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _asset_csp(path: Path, frame_ancestors: str) -> str:
    script_hashes: list[str] = []
    unsafe_hashes = False
    if path.suffix.lower() in {".html", ".htm"}:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        for body in _INLINE_SCRIPT_RE.findall(text):
            if body.strip():
                value = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
                script_hashes.append(f"'sha256-{value}'")
        for _, body in _INLINE_HANDLER_RE.findall(text):
            value = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
            script_hashes.append(f"'sha256-{value}'")
            unsafe_hashes = True
    hash_suffix = (" " + " ".join(dict.fromkeys(script_hashes))) if script_hashes else ""
    handler_suffix = " 'unsafe-hashes'" if unsafe_hashes else ""
    # The pinned native editor uses runtime-compiled templates. This applies
    # only to its static entry documents on the isolated Office origin.
    eval_suffix = " 'unsafe-eval'" if path.name == "index.html" and path.parent.name == "main" else ""
    return (
        "default-src 'none'; base-uri 'none'; object-src 'none'; "
        f"script-src 'self' 'wasm-unsafe-eval'{eval_suffix}{handler_suffix}{hash_suffix}; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "font-src 'self' blob:; worker-src 'self' blob:; frame-src 'self'; "
        "connect-src 'self' blob:; "
        f"frame-ancestors {frame_ancestors}"
    )


async def _send_error(send, status: int, error: str) -> None:
    body = json.dumps({"error": error}, separators=(",", ":")).encode()
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": body})


def office_install_rejection(request) -> dict | None:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    state = request.scope.get("state")
    authority = state.get("authority") if isinstance(state, dict) else None
    if isinstance(authority, dict) and authority.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        return {"available": False, "reason": "local_owner_required"}
    client = request.client.host if request.client else ""
    if not is_loopback_host(client):
        return {"available": False, "reason": "local_client_required"}
    main_hostname = request.url.hostname or ""
    if not is_loopback_host(main_hostname) or request.url.port != request.app.state.owner_auth.port:
        return {"available": False, "reason": "local_main_origin_required"}
    origin = request.headers.get("origin")
    if origin:
        try:
            parsed_origin = urlsplit(canonicalize_origin(origin))
        except (OwnerAuthError, ValueError):
            return {"available": False, "reason": "local_main_origin_required"}
        if not is_loopback_host(parsed_origin.hostname or "") or parsed_origin.port != request.app.state.owner_auth.port:
            return {"available": False, "reason": "local_main_origin_required"}
    return None


def office_host_availability(request, pack: OfficeAssetPack) -> dict:
    rejection = office_install_rejection(request)
    if rejection:
        return rejection
    if not pack.available:
        from .install import OFFICE_DOWNLOAD_BYTES
        return {"available": False, "reason": "not_installed", "installable": True, "downloadBytes": OFFICE_DOWNLOAD_BYTES}
    session = request.query_params.get("session_id", "")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", session):
        return {"available": False, "reason": "invalid_session_id"}
    return {
        "available": True,
        "moduleUrl": f"/api/documents/office-module/{OFFICE_PATCH_SHA256}.js",
        "hostUrl": f"http://host-{session}.office.localhost:{request.app.state.owner_auth.port}/office-host.html",
        "packageVersion": pack.manifest["packageVersion"],
        "hostBuildId": pack.manifest["hostBuildId"],
        "assetManifestDigest": hashlib.sha256(pack.runtime_manifest_bytes).hexdigest(),
        "selection": {"plugin": SELECTION_PLUGIN, "configUrl": f"/{_SELECTION_PATH}config.json"},
    }


class ParentModuleResponse(Response):
    """The pack's parent module (``npm/public-api.js``) on the main origin."""

    def __init__(self, pack: OfficeAssetPack, port: int):
        super().__init__()
        self.pack = pack
        self.port = port

    async def __call__(self, scope, receive, send):
        # Reuse the immutable inventory and open-file validation. The request
        # cannot select another pack entry or bypass the main API auth layer.
        await serve_asset({**scope, "path": "/npm/public-api.js"}, receive, send,
                          self.pack, self.port, "'none'")


__all__ = ["OfficeAssetPack", "ParentModuleResponse", "is_office_host", "load_installed_office_pack",
           "office_host_availability", "office_install_rejection", "serve_asset"]
