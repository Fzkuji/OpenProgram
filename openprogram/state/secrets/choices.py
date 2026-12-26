"""What the user decided about secrets in requests: values and patterns of
their own to hide, and values the model may see.

Kept in ``secrets/request-redaction.sqlite`` beside the key placeholders are
made with, readable by the owner alone and archived only with
``--include-credentials``. A value of the user's own must be kept to be
found again, encrypted when encryption of secrets at rest is on; a value the
user allows is not: an entry holds its HMAC under that key (:func:`digest`),
which is compared with the HMAC of what a text holds.

A pattern is a text with wildcards, no regular expression: ``*`` stands for up
to 256 letters, digits, ``-`` and ``_``, ``?`` for one of them. It starts with
fixed characters and has two ``*`` at most, so it reads a long text quickly
and a slip in it cannot stop a request.

The Worker and the command line both read and write the file; a change of the
other process is seen within a second.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple

from openprogram.host._platform.language import tr

#: The shortest value, and the characters a pattern starts with: anything
#: shorter stands in ordinary text too, and the model would misread it.
SHORTEST = 6
FIXED_START = 3
MOST_ENTRIES = 500
ALWAYS, PROJECT = "always", "project"
_KEPT_FOR = 1.0  # seconds the file is trusted without asking for its time again
_WILD = {"*": r"[A-Za-z0-9_\-]{0,256}", "?": r"[A-Za-z0-9_\-]"}

_log = logging.getLogger(__name__)
_lock = threading.RLock()
_key: tuple[str, bytes] | None = None
_state: tuple[str, float, tuple[int, int] | None, dict[str, list[dict[str, Any]]]] | None = None
_compiled: tuple[dict[str, Any], tuple[tuple[re.Pattern[str] | str, str], ...]] | None = None
_files: _Files | None = None  # of the profile asked for last (_located)
_problem = ""  # why the file was not read the last time, or ""


class NotStored(RuntimeError):
    """The file of the choices cannot be read or written: nothing was changed."""


class NotAccepted(ValueError):
    """An entry that cannot be saved; ``code`` names why for a client's own words."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Files(NamedTuple):
    """Where a profile keeps the choices and the placeholder key."""

    state: str  # the profile's folder
    folder: Path
    file: Path
    name: str  # the file as a text


def _located() -> _Files | None:
    """This profile's files; ``None`` in a run that may not touch the profile. Every text of a request or an
    import asks, so the paths are put together once for a profile."""
    global _files
    from openprogram.state.paths import get_state_dir
    from openprogram.state.standalone import profile_closed

    if profile_closed():
        return None
    state = get_state_dir()
    known = _files
    if known is None or known.state != str(state):
        folder = state / "secrets"
        file = folder / "request-redaction.sqlite"
        known = _files = _Files(str(state), folder, file, str(file))
    return known


def placeholder_key() -> bytes:
    """This profile's key for placeholders and digests, made on first use. A
    run that may not touch the profile, or a folder that cannot be written,
    gets one for this process."""
    global _key
    located = _located()
    path = None if located is None else located.folder / "redaction.key"
    with _lock:
        if _key is not None and _key[0] == str(path or ""):
            return _key[1]
        key = b""
        if path is not None:
            try:
                key = _read_or_make_key(path)
            except OSError:
                key = b""
        if len(key) != 32:
            key = secrets.token_bytes(32)
        _key = (str(path or ""), key)
        return key


def _read_or_make_key(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        pass
    from openprogram.host._platform.filesystem import publish_new_file

    _make_folder(path.parent)
    part = path.with_name(f".redaction-{secrets.token_hex(8)}")
    descriptor = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(secrets.token_bytes(32))
    try:
        publish_new_file(part, path)
    except FileExistsError:
        pass  # another process made it first
    finally:
        part.unlink(missing_ok=True)
    return path.read_bytes()


def digest(value: str, key: bytes | None = None) -> str:
    """The HMAC of ``value`` under this profile's key, in hexadecimal digits."""
    return hmac.new(placeholder_key() if key is None else key, value.encode("utf-8", "surrogatepass"),
                    hashlib.sha256).hexdigest()


# The file

_TABLES = """
CREATE TABLE IF NOT EXISTS own (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS allowed (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, scope TEXT NOT NULL,
    project_id TEXT NOT NULL, project_name TEXT NOT NULL, created REAL NOT NULL
);
"""


def _make_folder(folder: Path) -> None:
    from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE

    folder.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)


def _file() -> Path | None:
    located = _located()
    return None if located is None else located.file


def _open(path: Path) -> sqlite3.Connection:
    if not path.exists():
        _make_folder(path.parent)
        path.touch(mode=0o600)
    db = sqlite3.connect(path, timeout=10.0)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")  # a removed value leaves no bytes behind
        db.executescript(_TABLES)
    except BaseException:
        db.close()  # an open handle keeps Windows from moving a damaged file
        raise
    return db


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


def _stored(text: str, path: Path) -> str:
    """An own entry's text as the file holds it."""
    from .envelope import encrypt_bytes, encrypt_secrets_enabled

    if not encrypt_secrets_enabled():
        return text
    return json.dumps(encrypt_bytes(text.encode("utf-8", "surrogatepass"), state_dir=path.parent.parent))


def _plain(text: str, path: Path) -> str:
    from .envelope import ENVELOPE_MARKER, decrypt_bytes

    if ENVELOPE_MARKER not in text:
        return text
    return decrypt_bytes(text, state_dir=path.parent.parent).decode("utf-8", "surrogatepass")


def _read(path: Path) -> dict[str, list[dict[str, Any]]]:
    with closing(_open(path)) as db:
        data = {name: [dict(row) for row in db.execute(f"SELECT * FROM {name} ORDER BY created, id")]
                for name in ("own", "allowed")}
    for row in data["own"]:
        row["text"] = _plain_or_empty(row["text"], path)
    return data


def _plain_or_empty(text: str, path: Path) -> str:
    """An entry's text; ``""`` for one encrypted with a key that is gone: it
    hides nothing, and :func:`own` says so."""
    try:
        return _plain(text, path)
    except (ValueError, KeyError):
        _log.warning("an entry for request redaction was not decrypted")
        return ""


def _choices() -> dict[str, list[dict[str, Any]]]:
    """The file as it is now; the last one read while it cannot be read."""
    global _problem, _state
    located = _located()
    if located is None:
        return {"own": [], "allowed": []}
    path, name = located.file, located.name
    with _lock:
        now = time.monotonic()
        known = _state if _state is not None and _state[0] == name else None
        if known is not None and now - known[1] < _KEPT_FOR:
            return known[3]
        stamp = _stamp(path)
        if known is not None and known[2] == stamp:
            data = known[3]
        else:
            try:
                data = {"own": [], "allowed": []} if stamp is None else _read(path)
                _problem = ""
            except (OSError, ValueError, sqlite3.Error) as error:
                if not _problem:  # said once; the file is read again at the next look
                    _log.warning("the choices for request redaction were not read", exc_info=True)
                _problem, stamp = f"{path}: {error}", None
                data = known[3] if known is not None else {"own": [], "allowed": []}
        _state = (name, now, stamp, data)
        return data


def _change(work: Callable[[sqlite3.Connection, Path], Any]) -> Any:
    """Save what ``work`` does to the file in one transaction; what it answers."""
    global _state
    path = _file()
    if path is None:
        raise NotAccepted("no_profile", tr("This run may not change the profile.", "这次运行不能更改配置档。"))
    with _lock:
        try:
            with closing(_open(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                done = work(db, path)
        except (OSError, sqlite3.Error) as error:
            raise NotStored(f"{path}: {error}") from error
        _state = None
        return done


def _room(db: sqlite3.Connection, table: str) -> None:
    if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] >= MOST_ENTRIES:
        raise NotAccepted("full", tr(f"At most {MOST_ENTRIES} entries are kept.", f"最多保留 {MOST_ENTRIES} 个条目。"))


# Values and patterns of the user's own

def _pattern(text: str) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9])" + "".join(_WILD.get(char) or re.escape(char) for char in re.sub(r"\*+", "*", text)))


def own_entries() -> tuple[tuple[re.Pattern[str] | str, str], ...]:
    """Each own value, and each own pattern compiled, with its name: what
    :func:`own_values` looks for."""
    global _compiled
    data = _choices()
    with _lock:
        if _compiled is None or _compiled[0] is not data:
            out = []
            for row in data["own"]:
                text = row.get("text")
                if isinstance(text, str) and text:
                    name = str(row.get("name") or "")
                    out.append((_pattern(text) if row.get("kind") == "pattern" else text, name))
                    escaped = json.dumps(text, ensure_ascii=False)[1:-1]
                    if row.get("kind") != "pattern" and escaped != text:
                        out.append((escaped, name))  # as JSON holds it: a quote, a backslash or a line break
            _compiled = (data, tuple(out))
        return _compiled[1]


def own_values(text: str, entries: Iterable[tuple[re.Pattern[str] | str, str]] | None = None) -> list[tuple[str, str]]:
    """``(value, entry name)`` of what the user's own entries match in ``text``.
    A reader of many texts passes the ``entries`` it asked for once."""
    out: list[tuple[str, str]] = []
    for entry, name in own_entries() if entries is None else entries:
        if isinstance(entry, str):
            if entry in text:
                out.append((entry, name))
        else:
            out.extend((match.group(0), name) for match in entry.finditer(text))
    return out


def check_own(kind: str, text: str) -> str:
    """``text`` as it is saved, or :class:`NotAccepted`."""
    text = text.strip()
    if kind == "value":
        if len(text) < SHORTEST:
            raise NotAccepted("too_short", tr(
                f"A value needs at least {SHORTEST} characters: a shorter one also stands in ordinary text.",
                f"值至少需要 {SHORTEST} 个字符：更短的值也会出现在普通文字中。"))
        if len(text) > 8192:
            raise NotAccepted("too_long", tr("A value has at most 8192 characters.", "值最多 8192 个字符。"))
        return text
    if kind != "pattern":
        raise NotAccepted("kind", tr("An entry is a value or a pattern.", "条目只能是值或模式。"))
    if not text or any(char.isspace() for char in text) or len(text) > 200:
        raise NotAccepted("pattern", tr("A pattern has at most 200 characters and no spaces.", "模式最多 200 个字符，不能包含空格。"))
    if re.sub(r"\*+", "*", text).count("*") > 2:
        raise NotAccepted("pattern", tr("A pattern has at most two *.", "模式中最多有两个 *。"))
    if len(re.split(r"[*?]", text, maxsplit=1)[0]) < FIXED_START:
        raise NotAccepted("too_wide", tr(
            f"A pattern starts with at least {FIXED_START} characters before the first * or ?, or it would match ordinary words.",
            f"模式在第一个 * 或 ? 之前至少要有 {FIXED_START} 个字符，否则会匹配普通的词。"))
    return text


def add_own(name: str, kind: str, text: str) -> dict[str, Any]:
    """Hide ``text`` (a value or a pattern) from now on; its entry without the value."""
    text = check_own(kind, text)
    name = " ".join(name.split())[:80]
    if kind == "value" and name and (text in name):
        raise NotAccepted("name", tr("The name is shown in lists, so it must not contain the value.", "名称会显示在列表中，因此不能包含这个值。"))

    def work(db: sqlite3.Connection, path: Path) -> dict[str, Any]:
        for found in db.execute("SELECT * FROM own WHERE kind = ?", (kind,)).fetchall():
            if _plain_or_empty(found["text"], path) == text:  # there already: the new name is taken
                if name:
                    db.execute("UPDATE own SET name = ? WHERE id = ?", (name, found["id"]))
                return {**dict(found), "text": text, "name": name or found["name"]}
        _room(db, "own")
        row = {"id": secrets.token_hex(6), "name": name, "kind": kind, "text": text, "created": time.time()}
        db.execute("INSERT INTO own VALUES (:id, :name, :kind, :text, :created)", {**row, "text": _stored(text, path)})
        return row
    return _shown_own(_change(work))


def _shown_own(row: dict[str, Any]) -> dict[str, Any]:
    """An own entry for a list: a value never, only its length."""
    out = {name: row.get(name) for name in ("id", "name", "kind", "created")}
    out["unreadable"] = not row.get("text")
    if row.get("kind") == "pattern":
        out["pattern"] = row.get("text")
    else:
        out["length"] = len(str(row.get("text") or ""))
    return out


def own() -> list[dict[str, Any]]:
    return [_shown_own(row) for row in _choices()["own"]]


def problem() -> str:
    """Why the file is not read now (its entries then hide and allow nothing), or ``""``."""
    _choices()
    return _problem


def remove_own(entry_id: str) -> bool:
    return _remove("own", entry_id)


def _remove(table: str, entry_id: str) -> bool:
    path = _file()
    if path is None or not path.exists():
        return False
    return _change(lambda db, _: db.execute(f"DELETE FROM {table} WHERE id = ?", (entry_id,)).rowcount > 0)


# Values the model may see

def allow(value_digest: str, *, kind: str, name: str = "", project_id: str = "", project_name: str = "") -> dict[str, Any]:
    """Let the model see the value of ``value_digest``: in one project, or everywhere without one."""
    scope = PROJECT if project_id else ALWAYS

    def work(db: sqlite3.Connection, _path: Path) -> dict[str, Any]:
        found = db.execute("SELECT * FROM allowed WHERE digest = ? AND scope = ? AND project_id = ?",
                           (value_digest, scope, project_id)).fetchone()
        if found is not None:
            return dict(found)
        if scope == ALWAYS:  # it covers every project
            db.execute("DELETE FROM allowed WHERE digest = ?", (value_digest,))
        _room(db, "allowed")
        row = {"id": secrets.token_hex(6), "digest": value_digest, "kind": kind, "name": name, "scope": scope,
               "project_id": project_id, "project_name": project_name, "created": time.time()}
        db.execute("INSERT INTO allowed VALUES (:id, :digest, :kind, :name, :scope, :project_id, :project_name,"
                   " :created)", row)
        return row
    return _shown_allowed(_change(work))


def _shown_allowed(row: dict[str, Any]) -> dict[str, Any]:
    out = {name: row.get(name) for name in ("id", "kind", "name", "scope", "project_id", "project_name", "created")}
    out["placeholder"] = str(row.get("digest") or "")[:8]
    return out


def allowed() -> list[dict[str, Any]]:
    return [_shown_allowed(row) for row in _choices()["allowed"]]


def allowed_rows() -> list[dict[str, Any]]:
    """The allowed values with their digests, to compare with; for no client."""
    return _choices()["allowed"]


def revoke(entry_id: str) -> bool:
    """Hide an allowed value again."""
    return _remove("allowed", entry_id)


def allowed_digests(project_id: Callable[[], str]) -> frozenset[str]:
    """The digests the model may see; ``project_id`` is asked only when an entry needs it."""
    rows: Iterable[dict[str, Any]] = _choices()["allowed"]
    out = {row["digest"] for row in rows if row.get("scope") == ALWAYS and isinstance(row.get("digest"), str)}
    limited = [row for row in rows if row.get("scope") == PROJECT and isinstance(row.get("digest"), str)]
    if limited:
        here = project_id()
        out.update(row["digest"] for row in limited if here and row.get("project_id") == here)
    return frozenset(out)


__all__ = [
    "ALWAYS", "NotAccepted", "NotStored", "PROJECT", "add_own", "allow", "allowed", "allowed_digests", "allowed_rows",
    "check_own", "digest", "own", "own_entries", "own_values", "placeholder_key", "problem", "remove_own", "revoke",
]
