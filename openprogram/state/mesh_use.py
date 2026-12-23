"""Whether this computer takes part in a mesh, as its database says.

Everything of the mesh that costs something while nothing happens (its
sockets, its announcements, its synchronisation) runs while the mesh is in
use, and only then. It is in use while a computer is paired, a pairing waits
to be redeemed, or a relay is configured. That the database exists says
nothing: opening the store makes it.

:func:`mesh_use` answers without making the database and without loading the
store, whose keys need cryptography. The answer is kept until the store
commits a change of it (:func:`use_changed`). A change another process made
is found when somebody asks with ``fresh``, which the server's transport
does off its event loop every few minutes, or after :data:`KEPT_SECONDS`;
so a request that asks on the loop reads memory.

``operations.mesh.use`` adds what is not in the database: a page that looks
for computers, a relay named in the environment, and the setting that keeps
this computer findable.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import sqlite3
import threading
import time
from typing import Any, Callable

from openprogram.host._platform import changes
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import configured_relational_dialect, open_relational_store

_log = logging.getLogger(__name__)

#: Signalled after a commit that may change whether the mesh is in use.
USE_TOPIC = "mesh.use"
#: How long an answer stands when nothing in this process changed it.
KEPT_SECONDS = 600.0

_USE = (
    ("mesh_peers", "(SELECT COUNT(*) FROM mesh_peers WHERE status <> 'revoked')"),
    ("mesh_pairings", "(SELECT MAX(expires_at) FROM mesh_pairings WHERE used_at IS NULL)"),
    ("mesh_relay_endpoints", "(SELECT COUNT(*) FROM mesh_relay_endpoints WHERE active = 1)"),
    ("mesh_compute_leases", "(SELECT MIN(expires_at) FROM mesh_compute_leases WHERE status = 'active')"),
)
#: The row :meth:`MeshUse.from_row` takes, in the order of its fields.
USE_SQL = "SELECT " + ", ".join(what for _table, what in _USE)


@dataclass(frozen=True)
class MeshUse:
    """What the mesh's database says of its use."""

    #: Computers paired and not revoked, reachable or not.
    peers: int = 0
    #: When the last pairing nobody redeemed yet expires.
    pairing_until: float = 0.0
    relays: int = 0
    #: When the next lease on this computer's resources runs out, 0 without one.
    lease_until: float = 0.0

    @classmethod
    def from_row(cls, row: Any) -> "MeshUse":
        return cls(peers=int(row[0] or 0), pairing_until=float(row[1] or 0.0),
                   relays=int(row[2] or 0), lease_until=float(row[3] or 0.0))

    def in_use(self, now: float | None = None) -> bool:
        return bool(self.peers or self.relays or self.pairing_until > (time.time() if now is None else now))


_lock = threading.Lock()
#: The database asked and the store open on it, when (``time.monotonic``), and the answer.
_kept: tuple[str, Any, float, MeshUse] | None = None
#: The database last read and what it said, for a moment in which it cannot be read.
_last: tuple[str, MeshUse] = ("", MeshUse())
#: The store open on the database in this process; its module, which is above this one, says which.
_open_store: Callable[[], Any] = lambda: None


def _path():
    return get_state_dir() / "agents" / "mesh_federation.db"


def _read(store: Any) -> MeshUse:
    if store is not None:
        return store.use()
    if configured_relational_dialect() == "postgres":
        opened_here = open_relational_store("mesh_federation", _path())
        try:
            return _of_tables(lambda name: opened_here.fetchone("SELECT to_regclass(?)", (name,))[0] is not None,
                              opened_here.fetchone)
        finally:
            opened_here.close()
    path = _path()
    if not path.exists():
        return MeshUse()
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
    try:
        tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return _of_tables(tables.__contains__, lambda sql: connection.execute(sql).fetchone())
    finally:
        connection.close()


def _of_tables(exists: Callable[[str], bool], fetchone: Callable[[str], Any]) -> MeshUse:
    """The answer of a database nobody opened here. A table an older version did not make has no rows."""
    return MeshUse.from_row([fetchone(f"SELECT {what}")[0] if exists(table) else 0 for table, what in _USE])


def _key() -> tuple[str, Any]:
    """The database asked and the store open on it."""
    return str(_path()), _open_store()


def kept() -> MeshUse | None:
    """The answer kept in memory, or ``None`` when asking would read the database."""
    path, store = _key()
    with _lock:
        known = _kept
    if known is not None and known[0] == path and known[1] is store and time.monotonic() - known[2] < KEPT_SECONDS:
        return known[3]
    return None


def mesh_use(*, fresh: bool = False) -> MeshUse:
    """What the database says now, or said when nothing here changed it since.

    With ``fresh`` a database that cannot be read raises: who opens and closes
    the connections by the answer leaves them as they are. Any other caller
    is given what it said last.
    """
    global _kept, _last
    known = None if fresh else kept()
    if known is not None:
        return known
    path, store = _key()
    with _lock:
        before = _kept
    try:
        found = _read(store)
    except Exception:  # noqa: BLE001 - locked by another process, on a disk that is away
        if fresh:
            raise
        _log.warning("the mesh's database cannot be read", exc_info=True)
        return _last[1] if _last[0] == path else MeshUse()
    with _lock:
        _last = (path, found)
        # A commit made while this read ran has cleared the answer: this one may be older.
        if _kept is before:
            _kept = (path, store, time.monotonic(), found)
    return found


def mesh_in_use() -> bool:
    return mesh_use().in_use()


def use_changed() -> None:
    """The store committed a change of what :func:`mesh_use` answers."""
    forget()
    changes.signal(USE_TOPIC)


def ask_store(open_store: Callable[[], Any]) -> None:
    """``open_store`` answers with the store open on the database, or ``None``."""
    global _open_store
    _open_store = open_store


def forget() -> None:
    """Ask the database again next time."""
    global _kept
    with _lock:
        # A new object each time, so that a read in progress sees the clearing.
        _kept = ("", None, 0.0, MeshUse())


__all__ = ["KEPT_SECONDS", "USE_SQL", "USE_TOPIC", "MeshUse", "ask_store", "forget", "kept", "mesh_in_use", "mesh_use",
           "use_changed"]
