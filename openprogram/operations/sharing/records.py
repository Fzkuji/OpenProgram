"""The links there are, kept in ``<state>/shares/shares.json``.

The Worker alone reads and writes the file: only a running Worker serves a
link, and every client changes links through it. A link's token is kept as it
is, because the owner can copy the link again; the file is readable by the user
alone and in no backup. A password is kept as a salted scrypt hash. Ending a
link deletes its copy and forgets it, so its address answers like one that
never existed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Callable, Iterable

_log = logging.getLogger(__name__)

PREFIX = "/share/"
CONVERSATION, PAGE = "conversation", "page"
#: How long a link lives when nothing else is said, and the longest a time can be.
DEFAULT_HOURS = 24
MAX_HOURS = 24 * 365
MIN_PASSWORD, MAX_PASSWORD = 6, 200
MAX_NAMES = 200
#: A visitor who typed the password is let in for this long, then asked again.
GRANT_SECONDS = 12 * 3600
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32}$")
_ID = re.compile(r"^[0-9a-f]{16}$")
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}

_lock = threading.RLock()
#: Links whose copy is being written now: :func:`sweep` leaves their folders alone.
_making: set[str] = set()


class ShareError(Exception):
    """A link that cannot be made or changed; ``code`` names why for a client's own words."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.status = code, status


@dataclass
class Share:
    id: str
    token: str
    kind: str
    title: str
    #: What was chosen: ``session_id``, ``head_id``, ``tools``, ``thinking``, ``files`` and ``language`` of a
    #: conversation; ``path``, ``root`` and ``folder`` of a page.
    source: dict[str, Any]
    ways: list[str]
    created_at: float
    #: The time the link ends, or ``None``: until the owner ends it.
    expires_at: float | None = None
    password: dict[str, str] | None = None
    #: Signs what a visitor holds after the password.
    key: str = ""
    #: The folder of the copy below the link's own, and the document it opens with.
    copy: str = ""
    entry: str = "index.html"
    copied_at: float = 0.0
    size: int = 0
    files: int = 0
    secrets_removed: int = 0
    #: Files a conversation names that are too large or not to be shown, and names a page has no file for.
    left_out: int = 0
    missing: list[str] = field(default_factory=list)
    #: The messages of a conversation's copy.
    messages: int = 0
    #: The files of the copy as the owner knows them, the first :data:`MAX_NAMES`.
    names: list[str] = field(default_factory=list)
    views: int = 0
    last_viewed_at: float | None = None

    def ended(self, now: float | None = None) -> bool:
        return self.expires_at is not None and (time.time() if now is None else now) >= self.expires_at

    def path(self) -> str:
        return f"{PREFIX}{self.token}/"


@dataclass
class _Kept:
    folder: Path
    port: int = 0
    shares: dict[str, Share] = field(default_factory=dict)


_kept: _Kept | None = None


def folder() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "shares"


def any_kept() -> bool:
    """Whether there may be a link, without reading the file: the Worker's start asks this."""
    return (folder() / "shares.json").is_file()


def _load() -> _Kept:
    global _kept
    where = folder()
    if _kept is not None and _kept.folder == where:
        return _kept
    from openprogram.state.files.last_good import load_json

    path = where / "shares.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    known = {item.name for item in fields(Share)}
    held = load_json(path, raw)
    held = held if isinstance(held, dict) else {}
    kept = _Kept(where, int(held.get("port") or 0))
    for row in held.get("shares") or []:
        try:
            share = Share(**{name: value for name, value in row.items() if name in known})
        except (AttributeError, TypeError):
            continue
        if _TOKEN.match(share.token) and share.kind in (CONVERSATION, PAGE):
            kept.shares[share.id] = share
    _kept = kept
    return kept


def _save(kept: _Kept) -> None:
    from openprogram.state.files.private import _private_atomic_write

    text = json.dumps({"port": kept.port, "shares": [asdict(share) for share in kept.shares.values()]}, ensure_ascii=False, indent=1)
    _private_atomic_write(kept.folder / "shares.json", lambda handle: handle.write(text.encode("utf-8")), root=kept.folder.parent)


def _discard(gone: Iterable[Share]) -> None:
    from openprogram.host._platform.filesystem import remove_tree

    for share in gone:
        try:
            remove_tree(folder() / share.id)
        except FileNotFoundError:
            pass
        except OSError as exc:
            # The link has ended either way; sweep() removes what is left.
            _log.warning("the copy of an ended link could not be deleted: %s", exc)


def _drop(kept: _Kept, wanted: Callable[[Share], bool]) -> list[Share]:
    gone = [share for share in kept.shares.values() if wanted(share)]
    if gone:
        for share in gone:
            kept.shares.pop(share.id, None)
        _save(kept)
        _discard(gone)
    return gone


@contextmanager
def making(share_id: str) -> Iterator[None]:
    """While the copy of a link is written, and until the link is kept or points at it."""
    with _lock:
        _making.add(share_id)
    try:
        yield
    finally:
        with _lock:
            _making.discard(share_id)


def sweep() -> None:
    """Delete copies no link has: one that could not be deleted while a visitor
    was reading it, and one whose making was cut off as the Worker ended."""
    from openprogram.host._platform.filesystem import remove_tree

    with _lock:
        kept = _load()
        try:
            for at in kept.folder.iterdir():
                if not _ID.match(at.name) or at.name in _making:
                    continue
                share = kept.shares.get(at.name)
                for gone in [at] if share is None else [copy for copy in at.iterdir() if copy.name != share.copy]:
                    remove_tree(gone, ignore_errors=True)
        except FileNotFoundError:
            pass


def active() -> list[Share]:
    """The links that open now, newest first. Links whose time is over are forgotten on the way."""
    with _lock:
        kept = _load()
        _drop(kept, Share.ended)
        return sorted(kept.shares.values(), key=lambda share: share.created_at, reverse=True)


def by_token(token: str) -> Share | None:
    if not _TOKEN.match(token or ""):
        return None
    with _lock:
        for share in _load().shares.values():
            if hmac.compare_digest(share.token, token):
                return None if share.ended() else share
    return None


def get(share_id: str) -> Share:
    with _lock:
        share = _load().shares.get(share_id)
        if share is None or share.ended():
            raise ShareError("not_found", "There is no such link.", 404)
        return share


def new(kind: str, title: str, source: dict[str, Any], ways: list[str], hours: float | None, password: str) -> Share:
    """A link that is not kept yet: :func:`keep` keeps it once its copy is made."""
    now = time.time()
    return Share(id=secrets.token_hex(8), token=secrets.token_urlsafe(24), kind=kind, title=title, source=source,
                 ways=checked_ways(ways), created_at=now, expires_at=expiry(hours, now),
                 password=hashed(password) if password else None, key=secrets.token_hex(32))


def keep(share: Share) -> Share:
    with _lock:
        kept = _load()
        kept.shares[share.id] = share
        _save(kept)
        return share


def change(share_id: str, alter: Callable[[Share], None]) -> Share:
    """Alter a link and keep it. One whose alteration is refused stays as it was."""
    with _lock:
        held = get(share_id)
        altered = replace(held)
        alter(altered)
        _load().shares[share_id] = altered
        _save(_load())
        return altered


def end(wanted: Callable[[Share], bool]) -> list[str]:
    """End the links ``wanted`` says yes to: their addresses stop answering and their copies are deleted."""
    with _lock:
        return [share.id for share in _drop(_load(), wanted)]


def end_of_conversations(session_ids: Iterable[str]) -> list[str]:
    """A deleted conversation takes its links with it."""
    gone = set(session_ids)
    if not gone or not any_kept():
        return []
    return end(lambda share: share.kind == CONVERSATION and share.source.get("session_id") in gone)


def viewed(share_id: str) -> None:
    with _lock:
        kept = _load()
        if (share := kept.shares.get(share_id)) is not None:
            share.views += 1
            share.last_viewed_at = time.time()
            _save(kept)


def port() -> int:
    with _lock:
        return _load().port


def remember_port(number: int) -> None:
    with _lock:
        kept = _load()
        if kept.port != number:
            kept.port = number
            _save(kept)


# What a link is made of

def checked_ways(ways: Iterable[str]) -> list[str]:
    from openprogram.operations.sharing.reach import WAYS

    chosen = [way for way in WAYS if way in set(ways)]
    if not chosen or set(ways) - set(WAYS):
        raise ShareError("bad_ways", "Choose who can open the link: this network (lan), your tailnet (tailnet), or both.")
    return chosen


def expiry(hours: float | None, now: float | None = None) -> float | None:
    if hours is None:
        return None
    if not 0 < hours <= MAX_HOURS:
        raise ShareError("bad_time", "A link lasts for up to 8760 hours (one year), or until you end it.")
    return (time.time() if now is None else now) + hours * 3600


def _derive(password: str, salt: str) -> str:
    # One keyboard writes "é" as one character and another as two.
    password = unicodedata.normalize("NFC", password)
    return hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), **_SCRYPT).hex()


def hashed(password: str) -> dict[str, str]:
    if len(password) < MIN_PASSWORD:
        raise ShareError("short_password", f"A password has at least {MIN_PASSWORD} characters.")
    if len(password) > MAX_PASSWORD:
        raise ShareError("long_password", f"A password has at most {MAX_PASSWORD} characters.")
    salt = secrets.token_hex(16)
    return {"salt": salt, "hash": _derive(password, salt)}


def password_matches(share: Share, password: str) -> bool:
    held = share.password
    return held is not None and hmac.compare_digest(_derive(password, held["salt"]), held["hash"])


def _mark(share: Share, visitor: str, until: int) -> str:
    said = f"{share.id}|{(share.password or {}).get('hash', '')}|{visitor}|{until}"
    return hmac.new(bytes.fromhex(share.key), said.encode(), hashlib.sha256).hexdigest()[:43]


def grant(share: Share, visitor: str) -> str:
    """What the address of a visitor who gave the password carries. It is good
    for that visitor's network address only, so a copied address asks again."""
    until = int(time.time()) + GRANT_SECONDS
    return f"{until}.{_mark(share, visitor, until)}"


def granted(share: Share, visitor: str, held: str) -> bool:
    until, _, mark = held.partition(".")
    # A visitor writes the address: anything but the digits and letters of grant() is no grant.
    if not held.isascii() or not until.isdigit() or len(until) > 12 or int(until) < time.time():
        return False
    return hmac.compare_digest(mark, _mark(share, visitor, int(until)))


__all__ = ["CONVERSATION", "DEFAULT_HOURS", "MAX_HOURS", "MAX_NAMES", "PAGE", "PREFIX", "Share", "ShareError", "active",
           "any_kept", "by_token", "change", "checked_ways", "end", "end_of_conversations", "expiry", "folder", "get", "grant", "granted", "hashed", "keep", "making", "new",
           "password_matches", "port", "remember_port", "sweep", "viewed"]
