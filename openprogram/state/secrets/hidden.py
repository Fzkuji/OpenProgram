"""What request redaction hid, without the values: which kinds in which
conversation, how often, and the values themselves only where sealed text of
a provider can still name them.

``run-state/hidden-secrets.sqlite`` holds three tables:

* ``hidden``: one row for each value of a conversation (or of an outside
  agent on the model gateway), by its placeholder: its kind, the name the text
  gave it, where it stood, when and in how many requests. It is what the chat
  and Settings show. No column holds the value or a part of it.
* ``counts``: requests with hidden secrets and hidden values, by day and kind.
* ``kept``: placeholder to value, encrypted with this profile's placeholder
  key, for requests that carry reasoning or a summary only the provider can
  read. Such text can name a placeholder after its source has left the
  conversation, also after a restart. A row ends with its conversation, or
  :data:`KEPT_DAYS` after its last use.

No backup holds the file. A private conversation leaves only its share of the
counts; what the chat shows of it stays in memory. The user's "once" for a
value stays in memory too, bound to one turn.
"""
from __future__ import annotations

import base64
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from openprogram.host._platform.filesystem import replace_file

from . import choices

_log = logging.getLogger(__name__)

#: The topic windows read on: its key is the conversation.
TOPIC = "hidden_secrets"
KEPT_DAYS = 30
ROW_DAYS = 90
COUNT_DAYS = 365
_DAY = 86400.0
_MOST_SHOWN = 200
#: What an outside agent's rows are filed under instead of a conversation.
AGENT = "agent:"

_TABLES = """
CREATE TABLE IF NOT EXISTS hidden (
    session TEXT NOT NULL, placeholder TEXT NOT NULL, digest TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
    place TEXT NOT NULL, first REAL NOT NULL, last REAL NOT NULL, requests INTEGER NOT NULL,
    PRIMARY KEY (session, placeholder)
);
CREATE INDEX IF NOT EXISTS hidden_last ON hidden(last);
CREATE TABLE IF NOT EXISTS counts (
    day TEXT NOT NULL, kind TEXT NOT NULL, amount INTEGER NOT NULL, PRIMARY KEY (day, kind)
);
CREATE TABLE IF NOT EXISTS kept (
    placeholder TEXT NOT NULL, sealed TEXT NOT NULL, session TEXT NOT NULL, last REAL NOT NULL,
    PRIMARY KEY (session, placeholder)
);
"""
_REQUESTS = ""  # the kind a day's requests are counted under

_lock = threading.RLock()
# What is still to be written, and the thread that writes it until nothing is left.
_waiting: "deque[tuple[Path, Callable[[sqlite3.Connection], None], str]]" = deque()
_writer: threading.Thread | None = None
_swept: str | None = None
# Private conversations, by session: rows as the table has them.
_private: dict[str, dict[str, dict[str, Any]]] = {}
# Values allowed for one turn: session -> digest -> the execution it is bound to.
_once: dict[str, dict[str, str]] = {}
# Placeholders asked for and not kept, each with the agent it was asked for, so
# that a stream asks once.
_MISSED_MOST = 1024
_missed: "OrderedDict[tuple[str, str], None]" = OrderedDict()


def _path() -> Path | None:
    from openprogram.state.paths import get_state_dir
    from openprogram.state.standalone import profile_closed

    return None if profile_closed() else get_state_dir() / "run-state" / "hidden-secrets.sqlite"


def _open(path: Path) -> sqlite3.Connection:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
    db = sqlite3.connect(path, timeout=5.0)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")  # a removed row leaves no bytes behind
        db.executescript(_TABLES)
    except BaseException:
        db.close()  # an open handle keeps Windows from moving a damaged file
        raise
    return db


def _write(work: Callable[[sqlite3.Connection], None], session: str = "") -> None:
    """Run ``work(db)`` on the writer thread, then tell the windows of the
    conversation ``session``: a request never waits for the disk."""
    global _writer
    path = _path()
    if path is None:
        return
    with _lock:
        _waiting.append((path, work, session))
        if _writer is None:
            _writer = threading.Thread(target=_drain, name="hidden-secrets")
            _writer.start()


def _drain() -> None:
    global _writer
    while True:
        with _lock:
            if not _waiting:
                _writer = None
                return
            path, work, session = _waiting.popleft()
        try:
            try:
                _run(path, work)
            except sqlite3.DatabaseError as error:
                if type(error) is not sqlite3.DatabaseError:  # locked, or a full disk
                    raise
                # The file is damaged. It only says what was hidden, so a new one goes on.
                replace_file(path, path.with_suffix(".damaged"))
                _run(path, work)
            if session:
                tell(session)
        except Exception:  # noqa: BLE001 - the next one is still written
            _log.warning("what request redaction hid was not recorded", exc_info=True)


def _run(path: Path, work: Callable[[sqlite3.Connection], None]) -> None:
    with closing(_open(path)) as db, db:
        _sweep(db, str(path))
        work(db)


def _sweep(db: sqlite3.Connection, path: str) -> None:
    """Remove what is past its time, once a day."""
    global _swept
    today = time.strftime("%Y-%m-%d")
    if _swept == path + today:
        return
    now = time.time()
    db.execute("DELETE FROM kept WHERE last < ?", (now - KEPT_DAYS * _DAY,))
    db.execute("DELETE FROM hidden WHERE last < ?", (now - ROW_DAYS * _DAY,))
    db.execute("DELETE FROM counts WHERE day < ?",
               (time.strftime("%Y-%m-%d", time.localtime(now - COUNT_DAYS * _DAY)),))
    _swept = path + today


def flush(timeout: float = 5.0) -> None:
    """Wait until everything noted so far is stored."""
    with _lock:
        writer = _writer
    if writer is not None:
        writer.join(timeout)


def note(session: str, found: Mapping[str, Mapping[str, Any]], *, private: bool = False, keep: bool = False) -> None:
    """One request of ``session`` left with the values of ``found`` hidden:
    placeholder to ``value``, ``digest``, ``kind``, ``name`` and ``place``.
    ``private``: nothing that names the conversation is stored. ``keep``: the
    request carries text sealed by the provider."""
    if not found:
        return
    now = time.time()
    rows = {placeholder: {"digest": row["digest"], "kind": row["kind"], "name": row["name"], "place": row["place"]}
            for placeholder, row in found.items()}
    if private and session:
        with _lock:
            held = _private.setdefault(session, {})
            for placeholder, row in rows.items():
                old = held.get(placeholder)
                held[placeholder] = {**row, "first": old["first"] if old else now, "last": now,
                                     "requests": (old["requests"] if old else 0) + 1}
    sealed: list[tuple[str, str]] = []
    if keep and not private:
        key = choices.placeholder_key()
        sealed = [(placeholder, _seal(str(row["value"]), key)) for placeholder, row in found.items()]
        agent = session.removeprefix(AGENT) if session.startswith(AGENT) else ""
        with _lock:
            for placeholder, _ in sealed:
                _missed.pop((agent, placeholder), None)

    def work(db: sqlite3.Connection) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        amounts: dict[str, int] = {_REQUESTS: 1}
        for row in rows.values():
            amounts[row["kind"]] = amounts.get(row["kind"], 0) + 1
        db.executemany("INSERT INTO counts VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET amount = amount + excluded.amount",
                       [(day, kind, amount) for kind, amount in amounts.items()])
        if session and not private:
            db.executemany(
                "INSERT INTO hidden VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1) ON CONFLICT DO UPDATE SET"
                " last = excluded.last, requests = requests + 1, name = CASE WHEN name = '' THEN excluded.name ELSE name END",
                [(session, placeholder, row["digest"], row["kind"], row["name"], row["place"], now, now)
                 for placeholder, row in rows.items()])
        db.executemany("INSERT INTO kept VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET last = excluded.last",
                       [(placeholder, text, session, now) for placeholder, text in sealed])

    _write(work, session)


def tell(session: str = "") -> None:
    """Say that what the windows show of ``session``, or of every conversation, changed."""
    from openprogram.host._platform import changes

    changes.publish(TOPIC)
    changes.signal(TOPIC, *([session] if session else []))


# The values sealed text can still name

def _seal(value: str, key: bytes) -> str:
    from .envelope import encrypt_bytes

    return json.dumps(encrypt_bytes(value.encode("utf-8", "surrogatepass"), master_key=key))


def kept(placeholder: str, agent: str = "") -> str | None:
    """The value of a placeholder an earlier process made, or ``None``: of a
    request of the gateway's agent ``agent``, or without one of a conversation
    of OpenProgram's own."""
    with _lock:
        if (agent, placeholder) in _missed:
            return None
    path = _path()
    value = None
    if path is not None and path.exists():
        try:
            with closing(_open(path)) as db:
                rows = db.execute("SELECT sealed, session FROM kept WHERE placeholder = ?", (placeholder,)).fetchall()
            row = next((row for row in rows if (row["session"] == AGENT + agent if agent
                                                else not row["session"].startswith(AGENT))), None)
            if row is not None:
                from .envelope import decrypt_bytes

                value = decrypt_bytes(json.loads(row["sealed"]), master_key=choices.placeholder_key()) \
                    .decode("utf-8", "surrogatepass")
        except (OSError, ValueError, sqlite3.Error):
            _log.debug("a kept value was not read", exc_info=True)
    if value is None:
        with _lock:
            _missed[agent, placeholder] = None
            while len(_missed) > _MISSED_MOST:
                _missed.popitem(last=False)
    return value


def kept_values(session: str) -> dict[str, str]:
    """Every kept value of ``session``, by placeholder."""
    from .envelope import decrypt_bytes

    out: dict[str, str] = {}
    rows = _rows("SELECT placeholder, sealed FROM kept WHERE session = ?", (session,))
    key = choices.placeholder_key() if rows else b""
    for row in rows:
        try:
            out[row["placeholder"]] = decrypt_bytes(json.loads(row["sealed"]), master_key=key).decode("utf-8", "surrogatepass")
        except (ValueError, KeyError):
            continue  # made with another key
    return out


def still_used(session: str) -> None:
    """``session`` goes on: what is kept for it stays for another :data:`KEPT_DAYS`,
    also a value that only its sealed text still names."""
    now = time.time()
    _write(lambda db: db.execute("UPDATE kept SET last = ? WHERE session = ?", (now, session)))


def forget_kept() -> int:
    """Remove every kept value; how many there were."""
    path = _path()
    if path is None or not path.exists():
        return 0
    flush()
    try:
        with closing(_open(path)) as db, db:
            count = db.execute("SELECT COUNT(DISTINCT placeholder) FROM kept").fetchone()[0]
            db.execute("DELETE FROM kept")
            return int(count)
    except (OSError, sqlite3.Error) as error:
        raise choices.NotStored(f"{path}: {error}") from error


def forget_session(session: str) -> None:
    """The conversation is deleted: remove what names it, and its kept values."""
    with _lock:
        _private.pop(session, None)
        _once.pop(session, None)
    path = _path()
    if path is None or not path.exists():
        return

    def work(db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM hidden WHERE session = ?", (session,))
        db.execute("DELETE FROM kept WHERE session = ?", (session,))
    _write(work)


# Allowed for one turn

def allow_once(session: str, digest: str) -> None:
    """Show the model this value in the running turn, or in the next one."""
    with _lock:
        _once.setdefault(session, {})[digest] = ""


def end_once(session: str, digest: str) -> None:
    with _lock:
        _once.get(session, {}).pop(digest, None)


def once_digests(session: str, execution: str) -> frozenset[str]:
    """What the turn ``execution`` may see. The first turn that asks takes an
    allowance, and a later one ends it; a call outside a turn (a title) gets
    and takes nothing."""
    if not execution:
        return frozenset()
    with _lock:
        held = _once.get(session)
        if not held:
            return frozenset()
        ended = [digest for digest, bound in held.items() if bound and bound != execution]
        for digest in ended:
            del held[digest]
        for digest in held:
            held[digest] = execution
        now = frozenset(held)
    if ended:
        tell(session)
    return now


def shown_once(session: str, execution: str) -> frozenset[str]:
    """The allowances the turn ``execution`` has taken; none is taken or ended here."""
    with _lock:
        return frozenset(digest for digest, bound in _once.get(session, {}).items() if execution and bound == execution)


def once_of(session: str) -> frozenset[str]:
    """What is allowed for the running or the next reply; an allowance whose turn ended is over."""
    from openprogram.state.facts.execution import turn_running

    running = turn_running(session)
    with _lock:
        held = _once.get(session, {})
        for digest in [digest for digest, bound in held.items() if bound and not running]:
            del held[digest]
        return frozenset(held)


# What clients show

def _rows(statement: str, values: Iterable[Any] = ()) -> list[dict[str, Any]]:
    path = _path()
    if path is None or not path.exists():
        return []
    try:
        with closing(_open(path)) as db:
            return [dict(row) for row in db.execute(statement, tuple(values))]
    except (OSError, sqlite3.Error):
        _log.warning("what request redaction hid was not read", exc_info=True)
        return []


def session_rows(session: str) -> list[dict[str, Any]]:
    """The values hidden in ``session``, the latest first, with the digest."""
    with _lock:
        held = _private.get(session)
        if held is not None:
            return sorted(({"session": session, "placeholder": name, **row} for name, row in held.items()),
                          key=lambda row: -row["last"])
    return _rows("SELECT * FROM hidden WHERE session = ? ORDER BY last DESC, first DESC LIMIT ?", (session, _MOST_SHOWN))


def find(session: str, placeholder: str) -> dict[str, Any] | None:
    return next((row for row in session_rows(session) if row["placeholder"] == placeholder), None)


def recent(limit: int = 50) -> list[dict[str, Any]]:
    """The values hidden last, one row each, whichever conversation they were in."""
    rows = _rows("SELECT *, MAX(last) AS latest, SUM(requests) AS total, COUNT(*) AS sessions FROM hidden"
                 " GROUP BY digest ORDER BY MAX(last) DESC LIMIT ?", (max(1, min(limit, _MOST_SHOWN)),))
    for row in rows:  # SQLite takes the other columns from the row with the latest use
        row["requests"] = row.pop("total")
        del row["latest"]
    return rows


def summary(days: int = 30) -> dict[str, Any]:
    """The last ``days`` days: requests with something hidden, how often a value was
    replaced in them, by kind, how many different ones, and how many values are kept.
    A private conversation's are not among the different ones: nothing tells them apart."""
    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - (max(1, days) - 1) * _DAY))
    totals = {row["kind"]: int(row["amount"]) for row in _rows(
        "SELECT kind, SUM(amount) AS amount FROM counts WHERE day >= ? GROUP BY kind", (since,))}
    requests = totals.pop(_REQUESTS, 0)
    held = _rows("SELECT COUNT(DISTINCT placeholder) AS amount FROM kept")
    different = _rows("SELECT COUNT(DISTINCT digest) AS amount FROM hidden WHERE last >= ?",
                      (time.mktime(time.strptime(since, "%Y-%m-%d")),))
    return {"days": days, "requests": requests, "values": sum(totals.values()),
            "different": int(different[0]["amount"]) if different else 0,
            "kinds": dict(sorted(totals.items(), key=lambda item: -item[1])),
            "kept": int(held[0]["amount"]) if held else 0, "kept_days": KEPT_DAYS}


__all__ = [
    "AGENT", "KEPT_DAYS", "TOPIC", "allow_once", "end_once", "find", "flush", "forget_kept", "forget_session", "kept", "kept_values",
    "note", "once_digests", "once_of", "recent", "session_rows", "shown_once", "still_used", "summary", "tell",
]
