"""A page the user shares, served to anyone with its link from this computer.

After yetone/magpie ``internal/artifact/share.go`` (``Share``, ``Shared``,
``ShareLatest``, ``Unshare``, ``OwnerLink``, ``validShareID``),
``internal/artifact/runtime.go`` (``SharedCaps``, ``SharedRuntime``),
``site/shares.js`` (``page``, ``shell``, ``content``, ``blobContent``),
``site/live.js`` (the visitors, ``session``, ``mint``, ``claimsOf``,
``cleanName``, ``placeOf``, ``rt/profiles`` and ``ShareLive``: its room,
``changed``, ``version``, ``drop`` and ``sweep``) and ``site/livedb.js``
(``parseRules``, ``compileRules``, ``levels``, ``can``, ``canRead`` and the
store's calls as a viewer makes them) (MIT License, Copyright (c) yetone).

magpie puts a copy of the page on usemagpie.ai, which serves it, its data,
its room and who is viewing to anyone with the link. OpenProgram runs no
such site: the user's own OpenProgram serves it, at the public address the
Anywhere switch gives this computer (``host/security/remote_access.py``,
Tailscale Funnel, Settings → Devices). Sharing asks for that address and
is refused without it. The link is ``<address>/gateway/shared/<share>/``.
Nothing is copied: the link shows the artifact's newest version, so each
one published after shows there (``ShareLatest``), and the page's visitors
read and write the page's own documents, as far as the rules of its ``db``
declaration let each one, so nothing is taken back when it stops being
shared. Only the user shares or stops sharing, never an agent.

Under ``/gateway/shared/``, which ``owner_auth.py`` lets in with no key and
from anywhere (nothing under it reaches an owner API):

* ``<share>/[<path>]`` — the link's page: the title, who else has it open and
  the viewer's name over a frame of the page. Its script
  (``artifact_runtime/share.js``, magpie ``shell``) signs the viewer in and
  hands the frame its session, and holds the room's one socket for it.
* ``<share>/_page/<path>`` — the page and its files, in a sandbox of their
  own (an opaque origin), with a shared copy's runtime: its data, its room
  and who is viewing once the session comes (:data:`SHARED_CAPS`), every
  other capability null. A browser that opens one at the top is sent to the
  link's page.
* ``_visitors`` (POST ``{name}``: ``{id, key, name}``) and ``_visitors/me``
  (GET, PATCH ``{name}``, with ``Authorization: Bearer <key>``) — a visitor,
  signed in by a name alone; the link's page keeps the key.
* ``<share>/_api/session`` (POST ``{visitor?, owner?, code?}``) —
  ``{api, token, exp, viewer, caps, ownerKey?}``: nobody signed in reads where
  the rules let level view and isn't in the room; a visitor interacts, a
  guest; the owner, who opened the owner's link (a one-time code traded for
  a key the link's page keeps), is the owner, with the id their pages here
  use, so ``data/users/<id>/`` they wrote is still theirs.
* ``<share>/_api/rt/db`` and ``rt/profiles`` (POST, the token in the body)
  and ``rt/live`` (a WebSocket, ``?t=<token>``) — the store's calls, the
  names of ids, and the room with which documents changed.

An asset of a shared page is served at its own address
(``artifact_page.py``, ``/gateway/artifacts/_blob/<id>``) as long as the
page is shared (``blobContent``).

The owner's calls (``routes/artifact_shares.py``): :func:`share`,
:func:`unshare`, :func:`owner_link` and :func:`listing`. Kept under
``<state>/artifacts/``, readable by the user alone: ``shares.json``, each
share's artifact, when it was shared, the owner's name there and the owner
keys, hashed; ``visitors.json``, each visitor's id and name by their key,
hashed. An owner's one-time code is held in memory for ten minutes.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from openprogram.host._platform.filesystem import replace_file

from . import artifact_store as store

PREFIX = "/gateway/shared/"
VISITORS = PREFIX + "_visitors"
#: What a shared copy is served (magpie ``SharedCaps``): its data, its room and who is viewing.
SHARED_CAPS = ("db", "room", "user")
#: A session's life, an owner's code's, a name's length (live.js).
TOKEN_TTL = 12 * 3600.0
CODE_TTL = 600.0
MAX_NAME = 40
#: Sign-ins an address makes in an hour (shares.js ``RATE``).
VISITOR_RATE = 30
MAX_SOCKETS, MAX_VIEWER_SOCKETS, MAX_PLACE_SOCKETS = 1000, 20, 50
MAX_ROOMS, MAX_PEERS, MAX_MESSAGE = 16, 200, 64 << 10
RATE, BURST = 40.0, 80.0
CALL_BODY, SMALL_BODY = 1 << 20, 4096
MAX_LIMIT, MAX_RULES, MAX_SEGMENTS, MAX_SEG_BYTES = 1000, 64, 16, 200
#: The link page's bar: who else has the page open, by name; nothing is sent in it.
BAR = "~"
LEVEL = {"view": 0, "interact": 1, "admin": 2, "owner": 3, "self": 4}
_UNSET = -1
_ID = re.compile(r"^[a-z2-7]{16}$")
_SEGMENT = re.compile(r"^[A-Za-z0-9_\-.~:@+]*$")
_ROOM = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,47}$")
_TOPIC = re.compile(r"^[a-z][a-z0-9_.-]{0,47}$")
PAGE_DIR, API_DIR = "_page", "_api"
SANDBOX = "allow-scripts allow-forms allow-modals allow-popups allow-popups-to-escape-sandbox allow-downloads"
_lock = threading.RLock()


class Unreachable(Exception):
    """This computer has no public address for a link to name."""


class NotShared(Exception):
    """The artifact isn't shared."""


# What is kept

def _file(name: str) -> Path:
    return store.root() / name


def _read(name: str) -> dict[str, Any]:
    try:
        raw = json.loads(_file(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write(name: str, value: dict[str, Any]) -> None:
    path = _file(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False)
    replace_file(tmp, path)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _ms(at: Optional[float] = None) -> int:
    return int((time.time() if at is None else at) * 1000)


def _random_id() -> str:
    """80 random bits in lowercase base32 (magpie ``validShareID``)."""
    return base64.b32encode(secrets.token_bytes(10)).decode().lower()


def _shares() -> dict[str, dict[str, Any]]:
    raw = _read("shares.json").get("shares")
    return {k: v for k, v in raw.items() if _ID.match(k) and isinstance(v, dict)} if isinstance(raw, dict) else {}


def _save_shares(shares: dict[str, dict[str, Any]]) -> None:
    _write("shares.json", {"shares": shares})


def valid_id(sid: str) -> bool:
    return bool(_ID.match(sid or ""))


def shared(ident: str) -> Optional[dict[str, Any]]:
    """Artifact ``ident``'s share, ``{id, artifact, at, ...}``, or ``None``."""
    with _lock:
        for sid, entry in _shares().items():
            if entry.get("artifact") == ident:
                return {"id": sid, **entry}
    return None


def lookup(sid: str) -> Optional[tuple[dict[str, Any], store.Artifact]]:
    """The share ``sid`` and its artifact; ``None`` for none. A share whose
    artifact was deleted goes with it."""
    if not valid_id(sid):
        return None
    with _lock:
        shares = _shares()
        entry = shares.get(sid)
        if entry is None:
            return None
        try:
            return {"id": sid, **entry}, store.get(str(entry.get("artifact") or ""))
        except store.NotFound:
            shares.pop(sid, None)
            _save_shares(shares)
            return None


def address() -> str:
    """This computer's public address while Anywhere answers there, else ""."""
    from openprogram.host.security.remote_access import anywhere
    return anywhere.address().rstrip("/")


def link_of(sid: str, base: str) -> str:
    return f"{base.rstrip('/')}{PREFIX}{sid}/" if base else ""


def share(ident: str) -> dict[str, Any]:
    """Shares artifact ``ident``'s newest version and each published after
    (magpie ``ShareLatest``): ``{id, url, version}``, at its link already when
    it is shared. :class:`Unreachable` without a public address."""
    a = store.get(ident)
    base = address()
    if not base:
        raise Unreachable("a shared page is served from this computer at its public address: turn on Anywhere "
                          "in Settings → Devices first")
    with _lock:
        shares = _shares()
        sid = next((k for k, v in shares.items() if v.get("artifact") == ident), "")
        if not sid:
            sid = _random_id()
            shares[sid] = {"artifact": ident, "at": time.time(), "owner_name": "", "owners": []}
            _save_shares(shares)
    return {"id": sid, "url": link_of(sid, base), "version": a.latest().n}


def unshare(ident: str) -> bool:
    """Takes artifact ``ident``'s link down: its pages open now close, and the
    owner keys go with it (magpie ``Unshare``, ``drop``). Whether it was shared."""
    with _lock:
        shares = _shares()
        gone = [sid for sid, entry in shares.items() if entry.get("artifact") == ident]
        for sid in gone:
            shares.pop(sid)
        if gone:
            _save_shares(shares)
        for code, (sid, _) in list(_codes.items()):
            if sid in gone:
                _codes.pop(code, None)
    for sid in gone:
        rooms.drop(sid)
    return bool(gone)


_codes: dict[str, tuple[str, float]] = {}


def owner_link(ident: str) -> str:
    """A link that opens the shared page as its owner, once: the link's page
    trades its code for a key it keeps (magpie ``OwnerLink``)."""
    entry = shared(ident)
    if entry is None:
        raise NotShared("it isn't shared")
    base = address()
    if not base:
        raise Unreachable("this computer has no public address now: turn on Anywhere in Settings → Devices")
    code = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        for old, (_, until) in list(_codes.items()):
            if until < now:
                _codes.pop(old, None)
        _codes[_hash(code)] = (entry["id"], now + CODE_TTL)
    return link_of(entry["id"], base) + "#owner=" + code


def listing() -> dict[str, Any]:
    """``{address, shares: [{artifact, title, id, url, version, at}]}``."""
    base = address()
    out = []
    with _lock:
        shares = _shares()
    for sid, entry in shares.items():
        try:
            a = store.get(str(entry.get("artifact") or ""))
        except store.NotFound:
            continue
        out.append({"artifact": a.id, "title": a.title, "id": sid, "url": link_of(sid, base),
                    "version": a.latest().n, "at": entry.get("at")})
    return {"address": base, "shares": out}


# Visitors (live.js)

def clean_name(text: Any) -> str:
    """A name as others see it: no control, format, private-use or separator
    characters but spaces, one space between words, at most 40 characters."""
    if not isinstance(text, str):
        return ""
    kept = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Co", "Zl", "Zp"))
    return " ".join(kept.split())[:MAX_NAME]


def _visitors() -> dict[str, dict[str, Any]]:
    raw = _read("visitors.json").get("visitors")
    return {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}


def new_visitor(name: str) -> dict[str, Any]:
    key = secrets.token_urlsafe(32)
    vid = _random_id()
    with _lock:
        visitors = _visitors()
        visitors[_hash(key)] = {"id": vid, "name": name, "created": _ms()}
        _write("visitors.json", {"visitors": visitors})
    return {"id": vid, "key": key, "name": name}


def visitor(key: Any) -> Optional[dict[str, str]]:
    """The visitor ``key`` is, ``{id, name}``; ``None`` for none."""
    if not isinstance(key, str) or not key or len(key) > 256:
        return None
    found = _visitors().get(_hash(key))
    return {"id": str(found.get("id") or ""), "name": str(found.get("name") or "")} if found else None


def rename_visitor(key: str, name: str) -> Optional[dict[str, str]]:
    with _lock:
        visitors = _visitors()
        found = visitors.get(_hash(key))
        if found is None:
            return None
        found["name"] = name
        _write("visitors.json", {"visitors": visitors})
        return {"id": str(found.get("id") or ""), "name": name}


def _names(ids: list[str]) -> dict[str, str]:
    want = set(ids)
    return {str(v.get("id")): str(v.get("name") or "") for v in _visitors().values() if v.get("id") in want}


_signins: dict[str, deque] = {}


def held(place: str, now: Optional[float] = None) -> bool:
    """Whether ``place`` signed in :data:`VISITOR_RATE` visitors this hour (shares.js ``held``)."""
    now = time.time() if now is None else now
    with _lock:
        seen = _signins.setdefault(place, deque())
        while seen and seen[0] < now - 3600:
            seen.popleft()
        if len(seen) >= VISITOR_RATE:
            return True
        seen.append(now)
        return False


def place_of(request: Any) -> str:
    """Who a request comes from, for counting: a hash of the address the
    public address's proxy saw (its one ``X-Forwarded-For``), an IPv6 one by
    its /64, else the peer's (magpie ``placeOf``)."""
    peer = str(getattr(getattr(request, "client", None), "host", "") or "")
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[-1].strip()
    ip = forwarded or peer
    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        return _hash("openprogram-share:" + ip)[:24] if ip else ""
    if parsed.version == 6:
        ip = str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return _hash("openprogram-share:" + str(ip))[:24]


# Sessions (live.js mint, claimsOf)

def _key() -> bytes:
    return store._mac("artifact-share-session").encode()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint(claims: dict[str, Any]) -> str:
    """A viewer's claims, signed: ``s`` the share, ``v`` their id ("" for
    nobody signed in), ``n`` their name, ``l`` their level, ``g`` guest, ``e``
    when it ends (ms)."""
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    return body + "." + _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())


def claims_of(token: Any, sid: str, now: Optional[int] = None) -> Optional[dict[str, Any]]:
    """A token's claims when it is ours, for ``sid``, and not over."""
    if not isinstance(token, str) or len(token) > 2048 or token.find(".") < 1:
        return None
    body, _, sig = token.partition(".")
    try:
        if not hmac.compare_digest(_unb64(sig), hmac.new(_key(), body.encode(), hashlib.sha256).digest()):
            return None
        claims = json.loads(_unb64(body))
    except (ValueError, TypeError):
        return None
    now = _ms() if now is None else now
    if not isinstance(claims, dict) or claims.get("s") != sid or not isinstance(claims.get("e"), int) \
            or claims["e"] <= now:
        return None
    return claims


def caps_of(a: store.Artifact) -> dict[str, Any]:
    """What the shared copy of ``a``'s newest version declares of
    :data:`SHARED_CAPS` (magpie ``SharedRuntime``)."""
    declared = a.latest().capabilities or {}
    return {k: (declared[k] if declared[k] is not None else {}) for k in SHARED_CAPS if k in declared}


def live(caps: dict[str, Any]) -> bool:
    """Whether a shared page has anything of a session: data, a room, a viewer."""
    return any(k in caps for k in SHARED_CAPS)


def session(sid: str, body: dict[str, Any]) -> Optional[dict[str, Any]]:
    """A session for the link's page (live.js ``session``); ``None`` when the
    page isn't shared."""
    found = lookup(sid)
    if found is None:
        return None
    entry, a = found
    caps = caps_of(a)
    owner, owner_key = False, None
    code = body.get("code")
    now = time.time()
    with _lock:
        if isinstance(code, str) and code:
            held_code = _codes.pop(_hash(code), None)
            if held_code is not None and held_code[0] == sid and held_code[1] > now:
                owner_key, owner = secrets.token_urlsafe(32), True
                shares = _shares()
                if sid in shares:
                    shares[sid]["owners"] = [*list(shares[sid].get("owners") or [])[-31:], _hash(owner_key)]
                    _save_shares(shares)
        given = body.get("owner")
        if not owner and isinstance(given, str) and given:
            owner = _hash(given) in (entry.get("owners") or [])
    who = visitor(body.get("visitor"))
    if owner:
        name = who["name"] if who else str(entry.get("owner_name") or "")
        if who and who["name"] != entry.get("owner_name"):
            with _lock:
                shares = _shares()
                if sid in shares:
                    shares[sid]["owner_name"] = who["name"]
                    _save_shares(shares)
        viewer = {"id": store.viewer_id(), "name": name, "level": "owner", "guest": False, "owner": True}
    elif who:
        viewer = {"id": who["id"], "name": who["name"], "level": "interact", "guest": True, "owner": False}
    else:
        viewer = {"id": "", "name": "", "level": "view", "guest": False, "owner": False}
    exp = _ms(now + TOKEN_TTL)
    token = mint({"s": sid, "v": viewer["id"], "n": viewer["name"], "l": LEVEL[viewer["level"]],
                  "g": viewer["guest"], "e": exp})
    out = {"api": f"{PREFIX}{sid}/{API_DIR}/rt", "token": token, "exp": exp, "viewer": viewer, "caps": caps}
    if owner_key:
        out["ownerKey"] = owner_key
    return out


def profiles(entry: dict[str, Any], caps: dict[str, Any], ids: Any) -> dict[str, Any]:
    """The names of ids, where the page declares user with the profile scope
    (live.js ``rt/profiles``)."""
    want = [x for x in ids if isinstance(x, str) and len(x) <= 64][:200] if isinstance(ids, list) else []
    owner_id = store.viewer_id()
    out = {x: {"id": x, "name": "", "guest": x != owner_id} for x in want}
    user = caps.get("user") if isinstance(caps.get("user"), dict) else {}
    scopes = user.get("scopes") if isinstance(user.get("scopes"), list) else []
    if "profile" in scopes and want:
        for x, name in _names(want).items():
            out[x]["name"] = name
        if owner_id in out:
            out[owner_id]["name"] = str(entry.get("owner_name") or "")
    return {"profiles": out}


# The db declaration's rules (livedb.js, magpie caps.go)

def _check_segment(seg: str) -> str:
    if seg == "":
        return "a path has no empty segment"
    if seg in (".", ".."):
        return f"{json.dumps(seg)} can't be a segment"
    if len(seg.encode()) > MAX_SEG_BYTES:
        return f"a segment is at most {MAX_SEG_BYTES} bytes"
    if not _SEGMENT.match(seg):
        return f"segment {json.dumps(seg)}: segments use letters, digits and _ - . ~ : @ + only"
    return ""


def _split(path: str) -> list[str]:
    path = path.strip("/")
    return path.split("/") if path else []


def parse_rules(decl: Any) -> list[tuple[list[str], int, int, bool]]:
    """The db capability's declaration (``{}`` or ``{"rules": [{path, read,
    write}]}``), checked and compiled (magpie ``ParseDBConfig``); a
    ``ValueError`` says what is wrong with it."""
    bad = ('it is {} or {"rules": [{"path": "votes", "read": "view", "write": "owner"}]}, where read and write '
           "are levels: view, interact, admin, owner or self")
    if decl is None:
        decl = {}
    if not isinstance(decl, dict):
        raise ValueError(bad)
    raw = {k.lower(): v for k, v in decl.items()}.get("rules")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError(bad)
    rules = []
    for r in raw:
        if r is None:
            r = {}
        if not isinstance(r, dict):
            raise ValueError(bad)
        fields = {k.lower(): v for k, v in r.items()}
        one = {}
        for k in ("path", "read", "write"):
            v = fields.get(k)
            if v is not None and not isinstance(v, str):
                raise ValueError(bad)
            one[k] = v or ""
        rules.append(one)
    if len(rules) > MAX_RULES:
        raise ValueError(f"{len(rules)} rules; the most is {MAX_RULES}")
    seen, self_prefix = set(), set()
    for i, r in enumerate(rules):
        segs = _split(r["path"])
        for j, seg in enumerate(segs):
            if seg == "{self}":
                if j != len(segs) - 1 or j == 0:
                    raise ValueError(f"rule {i}: {{self}} is the last segment of a path below a prefix")
                continue
            why = _check_segment(seg)
            if why:
                raise ValueError(f"rule {i}: {why}")
        if len(segs) > MAX_SEGMENTS:
            raise ValueError(f"rule {i}: a path has at most {MAX_SEGMENTS} segments")
        key = "/".join(segs)
        if key in seen:
            raise ValueError(f"rule {i}: a second rule for {json.dumps(r['path'])}")
        seen.add(key)
        if segs and segs[-1] == "{self}":
            self_prefix.add("/".join(segs[:-1]))
        for level in (r["read"], r["write"]):
            if level and level not in LEVEL:
                raise ValueError(f"rule {i}: {json.dumps(level)} isn't a level; they are view, interact, admin, "
                                 "owner and self")
    for i, r in enumerate(rules):
        segs = _split(r["path"])
        key = "/".join(segs)
        is_self = bool(segs) and segs[-1] == "{self}"
        if (r["read"] == "self" or r["write"] == "self") and (is_self or key not in self_prefix):
            raise ValueError(f"rule {i}: self goes only on the rule at the prefix of a {{self}} rule")
        if r["read"] == "self" and r["write"] != "self":
            raise ValueError(f"rule {i}: read self is valid only with write self")
        if key in self_prefix and (not r["read"] or not r["write"]):
            raise ValueError(f"rule {i}: the rule at a {{self}} rule's prefix sets both read and write")
        if r["read"] and r["write"] and LEVEL[r["write"]] < LEVEL[r["read"]]:
            raise ValueError(f"rule {i}: writing implies reading, so write is never below read")
    return _compile(rules)


def _compile(rules: list[dict[str, str]]) -> list[tuple[list[str], int, int, bool]]:
    """The declared rules and the defaults every declaration starts from
    (everyone admitted reads, interact writes, and each viewer's
    ``data/users/<id>/`` is theirs), shallow first so a deeper rule overrides."""
    out, declared = [], set()
    for r in rules:
        segs = _split(r["path"])
        out.append((segs, LEVEL[r["read"]] if r["read"] else _UNSET, LEVEL[r["write"]] if r["write"] else _UNSET,
                    bool(segs) and segs[-1] == "{self}"))
        declared.add("/".join(segs))
    if "data/users" not in declared:
        out.append((["data", "users"], LEVEL["self"], LEVEL["self"], False))
    if "data/users/{self}" not in declared:
        out.append((["data", "users", "{self}"], _UNSET, _UNSET, True))
    out.sort(key=lambda r: len(r[0]))
    return out


DEFAULT_RULES = _compile([])


def rules_of(caps: dict[str, Any]) -> list[tuple[list[str], int, int, bool]]:
    try:
        return parse_rules(caps.get("db"))
    except ValueError:
        return DEFAULT_RULES


def _levels(rules: list, segs: list[str], vid: str) -> tuple[int, int]:
    read, write = LEVEL["view"], LEVEL["interact"]
    above: dict[str, tuple[int, int]] = {}
    for rsegs, rread, rwrite, is_self in rules:
        if len(rsegs) > len(segs):
            continue
        match = True
        for i, seg in enumerate(rsegs):
            if seg == "{self}":
                if not (vid and segs[i] == vid):
                    match = False
                break
            if segs[i] != seg:
                match = False
                break
        if not match:
            continue
        if is_self:
            base = above.get("/".join(rsegs[:-1]), (read, write))
            read = min(read, base[0] if rread == _UNSET else rread)
            write = min(write, base[1] if rwrite == _UNSET else rwrite)
            continue
        above["/".join(rsegs)] = (read, write)
        if rread != _UNSET:
            read = rread
        if rwrite != _UNSET:
            write = rwrite
        if write < read:
            write = read
    return read, write


def can(rules: list, viewer: dict[str, Any], segs: list[str], write: bool) -> bool:
    """Whether ``viewer`` (``{id, level}``) reads or writes the path ``segs``."""
    read_need, write_need = _levels(rules or DEFAULT_RULES, segs, str(viewer.get("id") or ""))
    need = write_need if write else read_need
    return need != LEVEL["self"] and int(viewer.get("level") or 0) >= need


def can_read(rules: list, viewer: dict[str, Any], path: str) -> bool:
    """Whether ``viewer`` reads the document at ``path``, or, for a
    collection's path, some document in it."""
    if not isinstance(path, str) or not path:
        return False
    segs = path.split("/")
    doc = len(segs) % 2 == 0
    try:
        store.check_path(path, doc)
    except store.Refused:
        return False
    rules = rules or DEFAULT_RULES
    if doc:
        return can(rules, viewer, segs, False)
    ids = {""}
    vid = str(viewer.get("id") or "")
    if vid:
        ids.add(vid)
    for rsegs, *_ in rules:
        if len(rsegs) == len(segs) + 1 and rsegs[len(segs)] != "{self}":
            ids.add(rsegs[len(segs)])
    return any(can(rules, viewer, [*segs, x], False) for x in ids)


def db_call(ident: str, rules: list, viewer: dict[str, Any], c: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """One store call of a viewer of the shared page: ``(status, body)``
    (livedb.js ``Store.call``): what they can't read is not there, and a
    write they can't make is refused."""
    def error(status: int, code: str, message: str) -> tuple[int, dict[str, Any]]:
        return status, {"error": {"code": code, "message": message}}
    op, path, data = c.get("op"), str(c.get("path") or ""), c.get("data")
    try:
        if op == "get":
            segs = store.check_path(path, True)
            return 200, {"doc": store.doc(ident, path) if can(rules, viewer, segs, False) else None}
        if op == "query":
            collection = str(c.get("collection") or "")
            segs = store.check_path(collection, False)
            limit = c.get("limit") if isinstance(c.get("limit"), int) and not isinstance(c.get("limit"), bool) else 0
            if limit < 0 or limit > MAX_LIMIT:
                raise store.Refused(f"a limit is 1 to {MAX_LIMIT}")
            docs = [d for d in store.query(ident, collection, where=c.get("where") or [],
                                           order_by=str(c.get("orderBy") or ""), desc=bool(c.get("desc")))
                    if can(rules, viewer, [*segs, d["id"]], False)]
            return 200, {"docs": docs[:limit] if limit else docs}
        if op in ("set", "update", "delete", "acquire"):
            segs = store.check_path(path, True)
            if not can(rules, viewer, segs, True):
                raise store.Refused(f"this viewer can't write {path}")
            if op == "acquire":
                ms = c.get("ttlMs") if isinstance(c.get("ttlMs"), (int, float)) else 0
                lease = store.acquire(ident, path, str(c.get("holder") or ""), min(ms, 3_600_000) / 1000.0,
                                      data if isinstance(data, dict) else None)
                return 200, {"lease": lease}
            store.batch(ident, [{"op": op, "path": path, "data": data if data is not None else {}}])
            return 200, {}
    except store.Quota as exc:
        return error(400, "quota_exceeded", str(exc))
    except store.Refused as exc:
        return error(400, "invalid_argument", str(exc))
    except store.NotFound:
        return error(404, "revoked", "the page isn't shared any more")
    return error(400, "capability_removed", f"{json.dumps(op)} isn't a store call")


# The room (live.js ShareLive)

def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _too_big(value: Any) -> bool:
    from .artifact_room import too_big
    return too_big(value)


class Peer:
    """One open page of a share: its socket's viewer and what it is sent."""

    def __init__(self, viewer: dict[str, Any]) -> None:
        self.sid = "p_" + secrets.token_hex(8)
        self.id = str(viewer.get("id") or "")
        self.name = clean_name(viewer.get("name"))
        self.level = int(viewer.get("level") or 0)
        self.owner = self.level >= LEVEL["owner"]
        self.guest = bool(viewer.get("guest"))
        self.exp = int(viewer.get("exp") or 0)
        self.at = str(viewer.get("at") or "")
        self.out: asyncio.Queue[tuple[str, int]] = asyncio.Queue(maxsize=256)
        self.dead = asyncio.Event()
        self.tokens, self.last = BURST, 0.0

    def send(self, message: dict[str, Any], close: int = 0) -> None:
        if self.dead.is_set():
            return
        try:
            self.out.put_nowait((_json(message), close))
        except asyncio.QueueFull:
            self.dead.set()

    def allowed(self) -> bool:
        now = time.monotonic()
        if not self.last:
            self.last = now
        self.tokens = min(BURST, self.tokens + (now - self.last) * RATE)
        self.last = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class _Member:
    def __init__(self, presence: dict[str, Any], seq: int) -> None:
        self.presence = presence
        self.updated = _ms()
        self.seq = seq


class ShareState:
    """One share's open pages, their rooms and the watch on its artifact."""

    def __init__(self, sid: str, ident: str, caps: dict[str, Any]) -> None:
        self.sid, self.ident, self.caps = sid, ident, caps
        self.rules = rules_of(caps)
        self.peers: set[Peer] = set()
        self.rooms: dict[str, dict[Peer, _Member]] = {}
        self.seq = 0
        self.watcher: Optional[asyncio.Task] = None

    def peer_of(self, p: Peer, m: _Member, to: Peer) -> dict[str, Any]:
        return {"peer": p.sid, "by": (p.id or None) if "user" in self.caps else None, "isMe": bool(p.id) and
                p.id == to.id, "sameTab": p is to, "kind": "viewer", "guest": p.guest, "presence": m.presence,
                "updatedAt": m.updated}

    def tell(self, name: str, make, skip: Optional[Peer] = None) -> None:
        for to in list(self.rooms.get(name) or {}):
            if to is not skip:
                to.send(make(to))

    def joined(self, p: Peer, name: str, ref: Any) -> None:
        room = self.rooms.get(name) or {}
        peers = [self.peer_of(q, room[q], p) for q in sorted(room, key=lambda q: room[q].seq)]
        p.send({"t": "joined", "ref": ref, "room": name, "peers": peers})

    def enter(self, p: Peer, name: str, presence: dict[str, Any]) -> None:
        self.seq += 1
        member = self.rooms.setdefault(name, {})[p] = _Member(presence, self.seq)
        self.tell(name, lambda to: {"t": "peer", "room": name, "peer": self.peer_of(p, member, to)}, p)

    def leave(self, p: Peer, name: str) -> None:
        room = self.rooms.get(name) or {}
        if room.pop(p, None) is None:
            return
        if not room:
            self.rooms.pop(name, None)
        self.tell(name, lambda to: {"t": "gone", "room": name, "peer": p.sid})

    def gone(self, p: Peer) -> None:
        self.peers.discard(p)
        for name in [k for k, r in self.rooms.items() if p in r]:
            self.leave(p, name)

    def handle(self, p: Peer, raw: str) -> None:
        def fail(code: str, message: str, ref: Any = None) -> None:
            out = {"t": "error", "code": code, "message": message}
            if ref is not None:
                out["ref"] = ref
            p.send(out)
        if len(raw.encode()) > MAX_MESSAGE:
            return fail("invalid_argument", "a message is text, at most 64 KiB")
        if p.exp and p.exp < _ms():
            p.send({"t": "error", "code": "expired", "message": "the session ended"}, close=4002)
            return
        try:
            m = json.loads(raw)
        except ValueError:
            return fail("invalid_argument", "a message is JSON")
        if not isinstance(m, dict):
            return fail("invalid_argument", "a message is an object")
        ref = m.get("ref") if isinstance(m.get("ref"), (str, int, float)) and not isinstance(m.get("ref"), bool) \
            else None
        if m.get("room") == BAR:
            return self.bar(p, m, ref, fail)
        if "room" not in self.caps:
            return fail("not_granted", "the page doesn't declare room", ref)
        if not p.id:
            return fail("not_granted", "sign in to be in the room", ref)
        name = m.get("room") if isinstance(m.get("room"), str) else ""
        if name and not _ROOM.match(name):
            return fail("invalid_argument", "a room's name is ^[a-z0-9][a-z0-9_.-]{0,47}$", ref)
        room = self.rooms.get(name) or {}
        cur = room.get(p)
        kind = m.get("t")
        if kind == "join":
            if not p.allowed():
                return fail("rate_limited", "joins are held to about 40 a second", ref)
            if cur is None:
                if name and sum(1 for k, r in self.rooms.items() if k not in ("", BAR) and p in r) >= MAX_ROOMS:
                    return fail("limit_reached", f"a page is in {MAX_ROOMS} rooms at most", ref)
                if len(room) >= MAX_PEERS:
                    return fail("limit_reached", f"a room holds {MAX_PEERS} pages at most", ref)
                self.enter(p, name, {})
            return self.joined(p, name, ref)
        if kind == "leave":
            if not p.allowed():
                return fail("rate_limited", "leaves are held to about 40 a second", ref)
            return self.leave(p, name)
        if kind == "presence":
            if cur is None:
                return fail("invalid_argument", "join the room first", ref)
            patch = m.get("patch")
            if not isinstance(patch, dict):
                return fail("invalid_argument", "a presence patch is an object", ref)
            if not p.allowed():
                return fail("rate_limited", "presence is held to about 40 a second", ref)
            merged = dict(cur.presence)
            for k, v in patch.items():
                if k in ("__proto__", "constructor", "prototype"):
                    return fail("invalid_argument", k + " can't be a key", ref)
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
            if _too_big(merged):
                return fail("invalid_argument", "presence is 4096 bytes of JSON at most, 8 deep", ref)
            cur.presence, cur.updated = merged, _ms()
            now = cur
            return self.tell(name, lambda to: {"t": "peer", "room": name, "peer": self.peer_of(p, now, to)}, p)
        if kind == "emit":
            if cur is None:
                return fail("invalid_argument", "join the room first", ref)
            topic = m.get("topic")
            if not isinstance(topic, str) or not _TOPIC.match(topic):
                return fail("invalid_argument", "a topic is ^[a-z][a-z0-9_.-]{0,47}$", ref)
            decl = self.caps.get("room") if isinstance(self.caps.get("room"), dict) else {}
            topics = decl.get("topics") if isinstance(decl.get("topics"), dict) else {}
            need = topics.get(topic) if isinstance(topics.get(topic), str) else "admin"
            if p.level < LEVEL.get(need, LEVEL["admin"]):
                return fail("not_permitted", f"only {need} and up send on {topic}", ref)
            has = "data" in m
            if has and _too_big(m["data"]):
                return fail("invalid_argument", "data is 4096 bytes of JSON at most, 8 deep", ref)
            if not p.allowed():
                return fail("rate_limited", "emits are held to about 40 a second", ref)
            by = (p.id or None) if "user" in self.caps else None

            def msg(to: Peer) -> dict[str, Any]:
                out = {"t": "msg", "room": name, "topic": topic, "from": {
                    "peer": p.sid, "by": by, "isMe": p.id == to.id, "sameTab": p is to, "kind": "viewer",
                    "guest": p.guest}}
                if has:
                    out["data"] = m["data"]
                return out
            return self.tell(name, msg)
        return fail("invalid_argument", "no such message", ref)

    def bar(self, p: Peer, m: dict[str, Any], ref: Any, fail) -> None:
        """The link page's own room: who else has the page open, by name."""
        if not p.id:
            return fail("not_granted", "sign in to be in the room", ref)
        if not p.allowed():
            return fail("rate_limited", "the bar's joins are held to about 40 a second", ref)
        inside = p in (self.rooms.get(BAR) or {})
        if m.get("t") == "leave":
            return self.leave(p, BAR) if inside else None
        if m.get("t") != "join":
            return fail("not_permitted", "nothing is sent in the page's bar", ref)
        if not inside:
            if len(self.rooms.get(BAR) or {}) >= MAX_PEERS:
                return fail("limit_reached", f"a room holds {MAX_PEERS} pages at most", ref)
            self.enter(p, BAR, {"name": p.name, "owner": p.owner})
        self.joined(p, BAR, ref)

    def changed(self, paths: list[str]) -> None:
        """Each page is told the documents it can read that were written."""
        for p in list(self.peers):
            mine = [x for x in paths if can_read(self.rules, {"id": p.id, "level": p.level}, x)]
            if mine:
                p.send({"t": "changed", "paths": mine})

    def close_all(self, message: dict[str, Any], code: int) -> None:
        for p in list(self.peers):
            p.send(message, close=code)
        self.rooms.clear()


class Rooms:
    """Every shared page's open sockets, on the event loop serving them."""

    def __init__(self) -> None:
        self.states: dict[str, ShareState] = {}
        self.loop: Optional[asyncio.AbstractEventLoop] = None

    def drop(self, sid: str) -> None:
        """The page isn't shared any more: every open page of it is told and
        closed (live.js ``drop``). Safe from any thread."""
        loop = self.loop
        if loop is None or loop.is_closed():
            return

        def close() -> None:
            state = self.states.get(sid)
            if state is not None:
                state.close_all({"t": "error", "code": "revoked", "message": "the page isn't shared any more"}, 4001)
        try:
            if asyncio.get_running_loop() is loop:
                close()
                return
        except RuntimeError:
            pass
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(close)

    def open(self, sid: str, ident: str, caps: dict[str, Any], viewer: dict[str, Any]) -> Optional[Peer]:
        """A page's socket, counted against the limits (live.js ``open``):
        ``None`` past one."""
        self.loop = asyncio.get_running_loop()
        state = self.states.get(sid)
        if state is None or state.ident != ident:
            state = self.states[sid] = ShareState(sid, ident, caps)
        now = _ms()
        for p in list(state.peers):
            if p.exp and p.exp < now:
                p.send({"t": "error", "code": "expired", "message": "the session ended"}, close=4002)
        if len(state.peers) >= MAX_SOCKETS:
            return None
        vid, at = str(viewer.get("id") or ""), str(viewer.get("at") or "")
        if vid and sum(1 for p in state.peers if p.id == vid) >= MAX_VIEWER_SOCKETS:
            return None
        if at and sum(1 for p in state.peers if p.at == at) >= MAX_PLACE_SOCKETS:
            return None
        p = Peer(viewer)
        state.peers.add(p)
        if state.watcher is None or state.watcher.done():
            state.watcher = asyncio.get_running_loop().create_task(self._watch(state))
        return p

    def state(self, sid: str) -> Optional[ShareState]:
        return self.states.get(sid)

    def gone(self, sid: str, p: Peer) -> None:
        state = self.states.get(sid)
        if state is None:
            return
        state.gone(p)
        if not state.peers:
            if state.watcher is not None:
                state.watcher.cancel()
            self.states.pop(sid, None)

    async def _watch(self, state: ShareState) -> None:
        """The artifact's changes, told to its open pages: documents written
        (``changed``), a new version (every view reloads), the artifact gone."""
        queue, stop = store.watch(state.ident)
        try:
            while True:
                change = await queue.get()
                if "paths" in change:
                    state.changed([str(x) for x in change.get("paths") or []])
                elif "version" in change:
                    state.close_all({"t": "version", "n": change["version"]}, 4000)
                elif not change:
                    state.close_all({"t": "error", "code": "revoked", "message": "the page is gone"}, 4001)
        finally:
            stop()


rooms = Rooms()


# Serving

def _plain(status: int, message: str):
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(message + "\n", status_code=status,
                             headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


_API_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Access-Control-Allow-Origin": "*"}


def _answer(status: int, body: Any):
    from fastapi.responses import JSONResponse
    return JSONResponse(body, status_code=status, headers=_API_HEADERS)


def _rt_error(status: int, code: str, message: str):
    return _answer(status, {"error": {"code": code, "message": message}})


def _refuse(status: int, message: str):
    return _answer(status, {"error": message})


async def _body(request: Any, most: int) -> Optional[dict[str, Any]]:
    got = bytearray()
    async for part in request.stream():
        got += part
        if len(got) > most:
            return None
    try:
        value = json.loads(bytes(got) or b"{}")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _bearer(request: Any) -> str:
    found = re.match(r"^Bearer\s+(\S+)$", request.headers.get("authorization") or "")
    return found.group(1) if found else ""


async def serve(request: Any, rest: str):
    """``/gateway/shared/<rest>``: the link's page, the page in its sandbox,
    a visitor's sign-in, a session and the runtime's calls."""
    method = request.method
    if rest in ("_visitors", "_visitors/me"):
        return await _visitors_call(request, rest == "_visitors/me")
    sid, _, sub = rest.partition("/")
    if not valid_id(sid):
        return _plain(404, "no such shared page")
    if sub.startswith(API_DIR + "/"):
        what = sub[len(API_DIR) + 1:]
        if method != "POST":
            return _rt_error(405, "invalid_argument", "POST")
        if what == "session":
            return await _session_call(request, sid)
        if what in ("rt/db", "rt/profiles"):
            return await _rt_call(request, sid, what[3:])
        return _rt_error(404, "invalid_argument", "no such call")
    if method not in ("GET", "HEAD"):
        return _plain(405, "a shared page is read with GET")
    if sub == PAGE_DIR or sub.startswith(PAGE_DIR + "/"):
        return await _content(request, sid, sub[len(PAGE_DIR) + 1:])
    return await _link_page(request, sid, sub)


async def _visitors_call(request: Any, me: bool):
    if not me:
        if request.method != "POST":
            return _refuse(405, "POST signs a visitor in")
        body = await _body(request, SMALL_BODY)
        name = clean_name((body or {}).get("name"))
        if not name:
            return _refuse(400, "a visitor needs a name")
        if held(place_of(request)):
            return _refuse(429, "too many sign-ins from here this hour; try again later")
        return _answer(201, await asyncio.to_thread(new_visitor, name))
    if request.method not in ("GET", "PATCH"):
        return _refuse(405, "GET reads, PATCH renames the visitor")
    key = _bearer(request)
    who = await asyncio.to_thread(visitor, key)
    if who is None:
        return _refuse(401, "no such visitor")
    if request.method == "GET":
        return _answer(200, who)
    name = clean_name((await _body(request, SMALL_BODY) or {}).get("name"))
    if not name:
        return _refuse(400, "a visitor needs a name")
    return _answer(200, await asyncio.to_thread(rename_visitor, key, name))


async def _session_call(request: Any, sid: str):
    body = await _body(request, SMALL_BODY) or {}
    out = await asyncio.to_thread(session, sid, body)
    if out is None:
        return _refuse(404, "no such shared page: it was taken down")
    return _answer(200, out)


async def _rt_call(request: Any, sid: str, what: str):
    found = await asyncio.to_thread(lookup, sid)
    if found is None:
        return _rt_error(404, "revoked", "the page isn't shared any more")
    entry, a = found
    caps = caps_of(a)
    body = await _body(request, CALL_BODY)
    if body is None:
        return _rt_error(400, "invalid_argument", "the body isn't JSON")
    claims = claims_of(body.get("t"), sid)
    if claims is None:
        return _rt_error(401, "expired", "the session ended; open the page again")
    viewer = {"id": str(claims.get("v") or ""), "level": int(claims.get("l") or 0)}
    if what == "profiles":
        return _answer(200, await asyncio.to_thread(profiles, entry, caps, body.get("ids")))
    if "db" not in caps:
        return _rt_error(403, "not_granted", "the page doesn't declare db")
    status, out = await asyncio.to_thread(db_call, a.id, rules_of(caps), viewer, body)
    return _answer(status, out)


def shared_runtime(caps: dict[str, Any]) -> dict[str, Any]:
    """The runtime a shared copy is served with (magpie ``SharedRuntime``)."""
    return {"api": "", "token": "", "caps": caps, "viewer": {"id": ""}, "shared": True}


async def _content(request: Any, sid: str, name: str):
    """The page or a file of it, in its sandbox, for the link page's frame
    (shares.js ``content``)."""
    from fastapi.responses import RedirectResponse, Response

    from .artifact_page import PAGE_CSP, content_type, served, with_runtime

    found = await asyncio.to_thread(lookup, sid)
    if found is None:
        return _plain(404, "this page isn't shared any more")
    _, a = found
    if request.headers.get("sec-fetch-dest") == "document":
        # opened at the top, never in the link's page: sent to it
        return RedirectResponse(PREFIX + sid + "/" + quote(name), status_code=302)
    try:
        where, a = await asyncio.to_thread(store.file, a.id, 0, name)
        body = await asyncio.to_thread(where.read_bytes)
    except (store.NotFound, FileNotFoundError):
        return _plain(404, "no such file here")
    except OSError as exc:
        return _plain(500, f"the page can't be read: {exc}")
    page = name in ("", store.PAGE)
    kind = "text/html; charset=utf-8" if page else content_type(name)
    if page:
        body = served(body)
    if kind.startswith("text/html"):
        body = with_runtime(body, shared_runtime(caps_of(a)))
    headers = {"Content-Security-Policy": PAGE_CSP, "X-Content-Type-Options": "nosniff",
               "Referrer-Policy": "no-referrer", "Access-Control-Allow-Origin": "*", "Cache-Control": "no-cache"}
    return Response(b"" if request.method == "HEAD" else body, media_type=kind, headers=headers)


_LIVE_CSS = """.me{flex:none;font:inherit;background:none;border:0;padding:0;cursor:pointer}
.peers{display:flex;align-items:center}
.peers span{display:grid;place-items:center;width:22px;height:22px;margin-left:-6px;border-radius:50%;border:2px solid var(--bg);background:var(--line);color:var(--fg);font-size:10px;font-weight:600}
.sheet{position:fixed;top:44px;right:12px;z-index:1;display:flex;flex-wrap:wrap;gap:8px;width:240px;padding:12px;border-radius:10px;background:var(--bg);border:1px solid var(--line);box-shadow:0 8px 28px rgba(0,0,0,.16);transform-origin:top right;transition:opacity .18s cubic-bezier(.23,1,.32,1),transform .18s cubic-bezier(.23,1,.32,1)}
.sheet[hidden]{display:none}
.sheet.in{opacity:0;transform:scale(.95)}
.sheet input{flex:1 1 100%;font:inherit;padding:6px 8px;border-radius:6px;border:1px solid var(--line);background:transparent;color:var(--fg)}
.sheet button{font:inherit;padding:5px 12px;border-radius:6px;border:1px solid var(--line);background:transparent;color:var(--fg);cursor:pointer}
.sheet button[type=submit]{background:var(--fg);color:var(--bg);border-color:var(--fg)}
.sheet button:active{transform:scale(.97)}
@media (prefers-reduced-motion:reduce){.sheet{transition:opacity .18s ease}.sheet.in{transform:none}}
"""


def link_page(sid: str, a: store.Artifact, sub: str, query: str) -> tuple[bytes, str]:
    """The link's page (shares.js ``page``): a slim bar with the title over a
    frame of the page; with the shell's script when the page has a session.
    The page and the nonce its CSP allows."""
    from .artifact_page import _script_json

    is_live = live(caps_of(a))
    nonce, key = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
    src = PREFIX + sid + "/" + PAGE_DIR + "/" + "/".join(quote(p) for p in sub.split("/") if p)
    if query:
        src += "?" + query
    title, desc = html.escape(a.title or "Shared page"), html.escape(a.description or "")
    frame_src = html.escape(src + "#openprogram-share=" + key if is_live else src)
    out = ('<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
           '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
           f"<title>{title}</title>\n")
    if desc:
        out += f'<meta name="description" content="{desc}">\n<meta property="og:description" content="{desc}">\n'
    out += (f'<meta property="og:title" content="{title}">\n<meta name="robots" content="noindex">\n'
            '<meta name="referrer" content="no-referrer">\n<style>\n'
            ":root{color-scheme:light dark;--bg:#fff;--fg:#1d1d1f;--mute:#6e6e73;--line:rgba(0,0,0,.1)}\n"
            "@media (prefers-color-scheme:dark){:root{--bg:#1c1c1e;--fg:#f5f5f7;--mute:#98989d;"
            "--line:rgba(255,255,255,.12)}}\n"
            "html,body{margin:0;height:100%;background:var(--bg);color:var(--fg)}\n"
            'body{display:flex;flex-direction:column;font:13px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",'
            "system-ui,sans-serif}\n"
            "header{flex:none;display:flex;align-items:center;gap:16px;height:40px;padding:0 16px;"
            "border-bottom:1px solid var(--line)}\n"
            "h1{flex:1;min-width:0;margin:0;font-size:13px;font-weight:600;overflow:hidden;text-overflow:ellipsis;"
            "white-space:nowrap}\n"
            ".me{color:var(--mute);white-space:nowrap;transition:color .15s ease}\n.me:hover{color:var(--fg)}\n"
            "iframe{flex:1;width:100%;border:0}\n" + (_LIVE_CSS if is_live else "") + "</style>\n</head>\n<body>\n"
            f'<header><h1 title="{title}">{title}</h1>')
    if is_live:
        out += '<span class="peers" hidden></span><button class="me" type="button" hidden></button>'
    out += (f'</header>\n<iframe src="{frame_src}" title="{title}" sandbox="{SANDBOX}" '
            'allow="clipboard-write; fullscreen" referrerpolicy="no-referrer"></iframe>\n')
    body = out.encode()
    if is_live:
        config = {"id": sid, "key": key, "base": PREFIX + sid, "visitors": VISITORS}
        body += ('<form class="sheet" hidden><input maxlength="40" autocomplete="nickname" '
                 'placeholder="Name others see" required><button type="submit">Join</button>'
                 '<button class="out" type="button" hidden>Sign out</button></form>\n'
                 f'<script nonce="{nonce}">').encode()
        from .artifact_page import asset
        body += asset("share.js") + b"(" + _script_json(config).encode() + b");</script>\n"
    return body + b"</body>\n</html>\n", nonce


async def _link_page(request: Any, sid: str, sub: str):
    from fastapi.responses import Response

    found = await asyncio.to_thread(lookup, sid)
    if found is None:
        return _plain(404, "this page isn't shared any more")
    _, a = found
    if sub:
        try:
            store.clean_path(sub)
        except store.Refused:
            return _plain(404, "no such page here")
    page, nonce = link_page(sid, a, sub, request.url.query)
    headers = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; "
                                          "style-src 'unsafe-inline'; frame-src 'self'; connect-src 'self'; "
                                          "base-uri 'none'; form-action 'none'"}
    return Response(b"" if request.method == "HEAD" else page, media_type="text/html; charset=utf-8",
                    headers=headers)


async def live_socket(ws: Any, sid: str) -> None:
    """``<share>/_api/rt/live?t=<token>``: the room, and which documents changed
    (live.js ``rt/live``, ``ShareLive.open``)."""
    from starlette.websockets import WebSocketDisconnect

    found = await asyncio.to_thread(lookup, sid)
    claims = claims_of(ws.query_params.get("t"), sid) if found is not None else None
    if found is None or claims is None:
        await ws.close(code=1008)
        return
    _, a = found
    caps = caps_of(a)
    # a signed-in viewer is in the bar's room on any page
    if not live(caps) and not claims.get("v"):
        await ws.close(code=1008)
        return
    viewer = {"id": claims.get("v") or "", "name": claims.get("n") or "", "level": claims.get("l") or 0,
              "guest": bool(claims.get("g")), "exp": claims.get("e") or 0, "at": place_of(ws)}
    p = rooms.open(sid, a.id, caps, viewer)
    if p is None:
        await ws.close(code=1013)
        return
    await ws.accept()
    p.send({"t": "hi", "sid": p.sid})
    state = rooms.state(sid)

    async def read() -> None:
        try:
            while True:
                got = await ws.receive()
                if got.get("type") == "websocket.disconnect":
                    return
                text = got.get("text")
                if text is not None and state is not None:
                    state.handle(p, text)
                elif got.get("bytes") is not None and len(got["bytes"]) > MAX_MESSAGE:
                    return
        except (WebSocketDisconnect, RuntimeError):
            return
        finally:
            p.dead.set()
    reader = asyncio.create_task(read())
    code = 1000
    try:
        while not p.dead.is_set():
            try:
                said, close = await asyncio.wait_for(p.out.get(), 5.0)
            except asyncio.TimeoutError:
                # a quiet socket whose session ended is closed (live.js sweep)
                if p.exp and p.exp < _ms():
                    code = 4002
                    break
                continue
            try:
                await ws.send_text(said)
            except Exception:  # noqa: BLE001 - the page went
                break
            if close:
                code = close
                break
    finally:
        rooms.gone(sid, p)
        reader.cancel()
        with contextlib.suppress(Exception):  # already closed
            await ws.close(code)


def asset_shared(aid: str) -> bool:
    """Whether asset ``aid`` belongs to a shared page, which serves it at its
    own address to anyone (shares.js ``blobContent``)."""
    from . import artifact_assets as assets
    try:
        where, _ = assets.blob(aid)
    except store.NotFound:
        return False
    return shared(where.parent.parent.name) is not None


__all__ = ["BAR", "DEFAULT_RULES", "LEVEL", "NotShared", "PREFIX", "SHARED_CAPS", "Unreachable", "VISITORS",
           "address", "asset_shared", "can", "can_read", "caps_of", "claims_of", "clean_name", "db_call",
           "link_of", "link_page", "listing", "live", "live_socket", "lookup", "mint", "new_visitor",
           "owner_link", "parse_rules", "place_of", "profiles", "rename_visitor", "rooms", "rules_of", "serve",
           "session", "share", "shared", "shared_runtime", "unshare", "valid_id", "visitor"]
