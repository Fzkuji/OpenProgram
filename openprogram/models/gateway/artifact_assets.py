"""Files people add to an artifact's page: its assets.

After yetone/magpie ``internal/artifact/assets.go`` (``UploadAsset``,
``CheckAsset``, ``AssetTypes``, ``AssetLimit``, ``Assets``,
``DeleteAsset``, ``BlobFile``, ``MaxAsset``, ``MaxAssets``,
``MaxAssetBytes``) and ``internal/artifact/svg.go`` (``SanitizeSVG``)
(MIT License, Copyright (c) yetone).

A page that declares ``assets`` uploads files (``_api/upload``), kept with
the artifact under ``<artifact>/assets/<asset id>`` and listed in
``assets.json``; every version of it shows one at :data:`BLOB_PATH` +
its id. An asset id is 160 random bits in lowercase base32. Only the
types in :data:`TYPES` are taken: markup only as an SVG, which is
rewritten without scripts, event handlers or foreign content, and text
only as UTF-8.
"""
from __future__ import annotations

import base64
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any, Optional
from xml.parsers import expat

from openprogram.host._platform.filesystem import replace_file

from . import artifact_store as store

#: Where an asset is served, by its id (magpie ``BlobPath``, at the gateway's).
BLOB_PATH = "/gateway/artifacts/_blob/"
MAX_ASSET = 20 << 20
MAX_SVG = 2 << 20
MAX_CODE = 16 << 20
MAX_ASSETS = 1000
MAX_BYTES = 1 << 30
TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml",
         "video/mp4", "video/webm", "application/pdf",
         "font/woff2", "font/woff", "font/ttf", "font/otf",
         "text/csv", "text/markdown", "application/json", "text/plain", "text/css", "text/javascript")
_TEXT = ("text/csv", "text/markdown", "application/json", "text/plain", "text/css", "text/javascript")
_ID = re.compile(r"^[a-z2-7]{32}$")
_blobs: dict[str, str] = {}


class AssetError(Exception):
    """An upload or call refused: ``code`` is the page's error code
    (``invalid_request``, ``unsupported_type``, ``too_large``, ``quota_or_state``)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def valid_id(aid: str) -> bool:
    return bool(_ID.match(aid or ""))


def new_id() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=").lower()


def limit_of(kind: str) -> int:
    """The most an asset of type ``kind`` may be (magpie ``AssetLimit``)."""
    return MAX_SVG if kind == "image/svg+xml" else MAX_CODE if kind in ("text/css", "text/javascript") else MAX_ASSET


def _folder(ident: str) -> Path:
    if not store.valid_id(ident):
        raise store.NotFound(f"{ident!r} isn't an artifact's id")
    return store.root() / ident


def _index(ident: str) -> Path:
    return _folder(ident) / "assets.json"


def _read(ident: str) -> list[dict[str, Any]]:
    try:
        raw = json.loads(_index(ident).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return [a for a in raw if isinstance(a, dict) and valid_id(str(a.get("id") or ""))] if isinstance(raw, list) else []


def _write(ident: str, assets: list[dict[str, Any]]) -> None:
    tmp = _folder(ident) / ".assets.json.tmp"
    tmp.write_text(json.dumps(assets, indent=1), encoding="utf-8")
    replace_file(tmp, _index(ident))


def usage(assets: list[dict[str, Any]]) -> dict[str, int]:
    return {"files": len(assets), "bytes": sum(int(a.get("sizeBytes") or 0) for a in assets),
            "maxFiles": MAX_ASSETS, "maxBytes": MAX_BYTES}


def as_json(asset: dict[str, Any]) -> dict[str, Any]:
    """An asset as the page reads it (magpie ``artifactAssetJSON``)."""
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(asset.get("createdAt") or 0)))
    return {"id": asset["id"], "url": BLOB_PATH + asset["id"], "contentType": asset.get("contentType"),
            "sizeBytes": asset.get("sizeBytes"), "createdAt": created}


def check(body: bytes, kind: str) -> bytes:
    """``body`` as an asset of type ``kind`` may be kept, or :class:`AssetError`
    (magpie ``CheckAsset``)."""
    if kind not in TYPES:
        if ";" in kind:
            raise AssetError("unsupported_type", f"the type is {kind.split(';', 1)[0].strip()!r} exactly, with no "
                                                 "parameters")
        raise AssetError("unsupported_type", f"{kind!r} isn't a type an asset may be; they are {', '.join(TYPES)}")
    if not body:
        raise AssetError("invalid_request", "the file is empty")
    if len(body) > limit_of(kind):
        raise AssetError("too_large", f"a {kind} asset is at most {limit_of(kind) >> 20} MiB")
    lead = body.removeprefix(b"\xef\xbb\xbf").lstrip(b" \t\r\n\f")
    if kind == "image/svg+xml":
        return sanitize_svg(body)
    if kind in _TEXT:
        try:
            body.decode("utf-8")
        except UnicodeDecodeError:
            raise AssetError("invalid_request", "a text file is UTF-8: re-encode it before uploading") from None
        if kind in ("text/css", "text/javascript"):
            if lead.startswith(b"<"):
                raise AssetError("unsupported_type", "a stylesheet or script doesn't start with markup")
            if b"\x00" in body:
                raise AssetError("unsupported_type", "a stylesheet or script is text")
    elif lead.startswith(b"<"):
        raise AssetError("unsupported_type", f"this starts with markup, so it isn't {kind}: markup uploads only as "
                                             "image/svg+xml")
    return body


def upload(ident: str, body: bytes, kind: str) -> dict[str, Any]:
    """Keeps ``body`` as a new asset of artifact ``ident`` (magpie ``UploadAsset``)."""
    body = check(body, kind)
    store.get(ident)
    aid = new_id()
    folder = _folder(ident) / "assets"
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{aid}.tmp"
    tmp.write_bytes(body)
    kept = False
    try:
        with store._lock:
            store.get(ident)
            assets = _read(ident)
            used = usage(assets)
            if used["files"] + 1 > MAX_ASSETS:
                raise AssetError("quota_or_state", f"an artifact holds at most {MAX_ASSETS} assets: delete some nothing "
                                                   "points at")
            if used["bytes"] + len(body) > MAX_BYTES:
                raise AssetError("quota_or_state", f"an artifact's assets are at most {MAX_BYTES >> 20} MiB together: "
                                                   "delete some nothing points at")
            replace_file(tmp, folder / aid)
            asset = {"id": aid, "contentType": kind, "sizeBytes": len(body), "createdAt": int(time.time())}
            _write(ident, [*assets, asset])
            kept = True
    finally:
        if not kept:
            tmp.unlink(missing_ok=True)
    _blobs[aid] = ident
    return asset


def listed(ident: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Artifact ``ident``'s assets and how much they hold (magpie ``Assets``)."""
    store.get(ident)
    assets = _read(ident)
    return assets, usage(assets)


def delete(ident: str, ref: str) -> bool:
    """Deletes the asset ``ref`` names (its id or url); whether it was there
    (magpie ``DeleteAsset``)."""
    aid = ref.removeprefix(BLOB_PATH)
    if not valid_id(aid):
        raise AssetError("invalid_request", "that isn't an asset's id or url")
    with store._lock:
        store.get(ident)
        assets = _read(ident)
        kept = [a for a in assets if a["id"] != aid]
        if len(kept) == len(assets):
            return False
        _write(ident, kept)
    _blobs.pop(aid, None)
    (_folder(ident) / "assets" / aid).unlink(missing_ok=True)
    return True


def _blob_in(ident: str, aid: str) -> Optional[tuple[Path, dict[str, Any]]]:
    found = next((a for a in _read(ident) if a["id"] == aid), None)
    where = _folder(ident) / "assets" / aid
    return (where, found) if found is not None and where.is_file() else None


def blob(aid: str) -> tuple[Path, dict[str, Any]]:
    """Where asset ``aid`` is and what it is, whichever artifact holds it
    (magpie ``BlobFile``); :class:`artifact_store.NotFound` for none."""
    if not valid_id(aid):
        raise store.NotFound("no such asset")
    ident = _blobs.get(aid)
    if ident:
        found = _blob_in(ident, aid)
        if found:
            return found
        _blobs.pop(aid, None)
    base = store.root()
    if base.is_dir():
        for folder in base.iterdir():
            if store.valid_id(folder.name) and (folder / "assets" / aid).is_file():
                found = _blob_in(folder.name, aid)
                if found:
                    _blobs[aid] = folder.name
                    return found
    raise store.NotFound("no such asset")


# An SVG kept as an asset (magpie svg.go)

_DROPPED = {"script", "foreignobject", "style", "link", "animate", "animatemotion", "animatetransform", "animatecolor",
            "set", "discard", "iframe", "embed", "object", "audio", "video", "handler", "listener", "meta", "base"}


def _attr_dropped(element: str, name: str, value: str) -> bool:
    """Whether an attribute runs something or reaches outside (magpie ``svgAttrDropped``)."""
    local = name.rsplit(":", 1)[-1].lower()
    if local.startswith("on"):
        return True
    flat = "".join(ch for ch in value if ch > " " and ch != "\x7f").lower()
    if "javascript:" in flat or "vbscript:" in flat:
        return True
    if local in ("href", "src"):
        if flat.startswith("data:"):
            return True
        if element.rsplit(":", 1)[-1].lower() == "use" and not flat.startswith("#"):
            return True
    return "url(data:" in flat or "url('data:" in flat or 'url("data:' in flat


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
            .replace("\r", "&#xD;").replace("\n", "&#xA;").replace("\t", "&#x9;"))


def _escape_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def sanitize_svg(body: bytes) -> bytes:
    """One well-formed ``<svg>`` document, rewritten without scripts, styles,
    animation, foreign content, event handlers, ``javascript:`` or ``data:``
    links; no DOCTYPE (so no entities of its own). :class:`AssetError`
    ``unsupported_type`` for anything else."""
    out: list[str] = []
    stack: list[str] = []
    state = {"skip": 0, "roots": 0}

    def refuse(why: str) -> None:
        raise AssetError("unsupported_type", why)

    def start(name: str, attrs: list[str]) -> None:
        if state["skip"]:
            state["skip"] += 1
            return
        if not stack:
            state["roots"] += 1
            if state["roots"] > 1 or name.rsplit(":", 1)[-1].lower() != "svg":
                refuse("an SVG asset is one <svg> document")
        if name.rsplit(":", 1)[-1].lower() in _DROPPED:
            state["skip"] = 1
            return
        out.append("<" + name)
        for key, value in zip(attrs[::2], attrs[1::2]):
            if not _attr_dropped(name, key, value):
                out.append(f' {key}="{_escape(value)}"')
        out.append(">")
        stack.append(name)

    def end(name: str) -> None:
        if state["skip"]:
            state["skip"] -= 1
            return
        if not stack or stack[-1] != name:
            refuse(f"the SVG's </{name}> closes nothing open")
        stack.pop()
        out.append(f"</{name}>")

    def text(data: str) -> None:
        if not state["skip"] and stack:
            out.append(_escape_text(data))

    def doctype(*_: Any) -> None:
        refuse("an SVG asset has no DOCTYPE")

    parser = expat.ParserCreate()
    parser.ordered_attributes = True
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = doctype
    parser.EntityDeclHandler = doctype
    try:
        parser.Parse(body, True)
    except expat.ExpatError as exc:
        refuse(f"the SVG isn't well-formed XML: {exc}")
    if not state["roots"]:
        refuse("an SVG asset is one <svg> document")
    if stack or state["skip"]:
        refuse("the SVG ends with elements still open")
    return "".join(out).encode("utf-8")


__all__ = ["AssetError", "BLOB_PATH", "MAX_ASSET", "MAX_ASSETS", "MAX_BYTES", "TYPES", "as_json", "blob", "check",
           "delete", "limit_of", "listed", "new_id", "sanitize_svg", "upload", "usage", "valid_id"]
