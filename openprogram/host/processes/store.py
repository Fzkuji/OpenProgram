"""Durable managed-process records, bounded output and supervisor commands."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import uuid

from .output import (
    HEAD_BYTES, TAIL_BYTES, TRIM_STEP_BYTES, Increment, assemble, increment, is_open, pieces, redrawn_from,
)

MAX_INPUT_BYTES = 64 * 1024
LIVE = frozenset({"starting", "running", "stopping"})
ACTIVE = LIVE | {"unknown"}
TERMINAL = frozenset({"exited", "stopped", "failed"})
COMMAND_KINDS = frozenset({"stop", "write", "interrupt", "resize"})
# A finished record, with its output, is kept this long after it ends; one
# whose supervisor ended without saying how the command ended, this long
# after that (``lost_at``).
RETENTION_SECONDS = 24 * 3600
PUBLIC_FIELDS = (
    "id", "session_id", "execution_id", "tool_call_id", "command", "cwd",
    "status", "started_at", "ended_at", "pid", "exit_code", "backend_id", "truncated",
    "tty", "background", "title",
)


def process_identity(pid: int | None) -> str | None:
    """Read birth identity only; recorded PIDs are never used to send signals.

    Compare it with ``host._platform.processes.same_start``: records written
    by earlier versions hold the text ``ps`` printed instead.
    """
    if not pid:
        return None
    from openprogram.host._platform.processes import process_start_token
    token = process_start_token(pid)
    if token and sys.platform.startswith("linux"):
        # Linux counts from the computer's start, and a record outlives that.
        try:
            return f"{token}:{Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()}"
        except OSError:
            pass
    return token


def _use_wal(db: sqlite3.Connection) -> None:
    """Turn on the write-ahead log, which opens its shared memory.

    Where a process was ended by force, Windows gives up its locks a moment
    before its mapped memory. SQLite then makes that file anew and fails.
    """
    end = time.monotonic() + 1.0
    while True:
        try:
            db.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as error:
            if (sys.platform != "win32" or error.sqlite_errorcode != sqlite3.SQLITE_IOERR_TRUNCATE
                    or time.monotonic() >= end):
                raise
        time.sleep(0.01)


#: A command's output, by its position in what the command printed
#: (``output.py``). ``processes.output`` holds the output of commands that a
#: supervisor of an earlier version still writes; it reads as the first row.
_OUTPUT_TABLE = """
                CREATE TABLE IF NOT EXISTS process_output (
                    process_id TEXT NOT NULL, position BIGINT NOT NULL, body {blob} NOT NULL,
                    PRIMARY KEY (process_id, position)
                );
"""

#: The database files whose tables this process has made, by file identity:
#: a file deleted and made again is a new file and gets its tables again.
_SCHEMA_READY: dict[str, tuple[int, int]] = {}


def uses_postgres() -> bool:
    """Whether the records are kept in Postgres. Every command starts a
    supervisor that asks, so without a configured server the relational layer
    is not loaded for the answer."""
    if not os.environ.get("OPENPROGRAM_POSTGRES_DSN", "").strip():
        return False
    from openprogram.state.relational import configured_relational_dialect

    return configured_relational_dialect() == "postgres"


class ProcessStore:
    """The records in ``path``. Each operation opens the database and closes
    it again, so a store that is only kept around holds no file; one that does
    many operations keeps its connection with ``keep_open`` or :meth:`held`,
    because the close of a database's last connection writes its log back.

    ``keep_open`` is for the life of a process and has no effect on Windows:
    a write there is told to those who watch the file (``record_changes``)
    only once a handle of it is closed, and a file that is open cannot be
    moved or deleted."""

    def __init__(self, path: str | Path | None = None, *, relational=None, keep_open: bool = False):
        self._holds = 1 if keep_open and os.name != "nt" else 0
        self._kept: sqlite3.Connection | None = None
        self._kept_file: tuple[int, int] | None = None
        self._kept_lock = threading.RLock()
        if path is None:
            from openprogram.state.paths import get_state_dir
            path = get_state_dir() / "processes.db"
        self.path = Path(path).resolve()
        if relational is None and uses_postgres():
            from openprogram.state.relational import open_relational_store

            relational = open_relational_store("managed_processes", self.path)
        self._rel = relational
        self._is_pg = bool(self._rel is not None and self._rel.dialect == "postgres")
        if self._rel is not None:
            from openprogram.state.relational import SchemaMigration

            self._rel.apply_migrations(
                "managed_processes",
                [
                    SchemaMigration(
                        version=1,
                        description="create processes and process_commands tables",
                        sql_sqlite="""
                            CREATE TABLE IF NOT EXISTS processes (
                                id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                                execution_id TEXT, record TEXT NOT NULL, output BLOB NOT NULL DEFAULT X'',
                                output_start INTEGER NOT NULL DEFAULT 0, poll_offset INTEGER NOT NULL DEFAULT 0
                            );
                            CREATE INDEX IF NOT EXISTS processes_session ON processes(session_id);
                            CREATE INDEX IF NOT EXISTS processes_execution ON processes(execution_id);
                            CREATE TABLE IF NOT EXISTS process_commands (
                                id TEXT PRIMARY KEY, process_id TEXT NOT NULL, kind TEXT NOT NULL,
                                input TEXT, status TEXT NOT NULL, error TEXT, created_at REAL NOT NULL
                            );
                        """,
                        sql_postgres="""
                            CREATE TABLE IF NOT EXISTS processes (
                                seq BIGSERIAL,
                                id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                                execution_id TEXT, record TEXT NOT NULL, output BYTEA NOT NULL DEFAULT ''::bytea,
                                output_start BIGINT NOT NULL DEFAULT 0, poll_offset BIGINT NOT NULL DEFAULT 0
                            );
                            CREATE INDEX IF NOT EXISTS processes_session ON processes(session_id);
                            CREATE INDEX IF NOT EXISTS processes_execution ON processes(execution_id);
                            CREATE TABLE IF NOT EXISTS process_commands (
                                id TEXT PRIMARY KEY, process_id TEXT NOT NULL, kind TEXT NOT NULL,
                                input TEXT, status TEXT NOT NULL, error TEXT, created_at DOUBLE PRECISION NOT NULL
                            );
                        """,
                    ),
                    SchemaMigration(
                        version=2,
                        description="keep output in rows of its own",
                        sql_sqlite=_OUTPUT_TABLE.format(blob="BLOB"),
                        sql_postgres=_OUTPUT_TABLE.format(blob="BYTEA"),
                    ),
                ],
            )
            return
        # A window reads its programs on every notice and each read makes a
        # store: the tables are made once per file, not once per read.
        try:
            made = self.path.stat()
        except OSError:
            made = None
        if made is not None and _SCHEMA_READY.get(str(self.path)) == (made.st_ino, made.st_dev):
            if os.name == "posix" and made.st_mode & 0o777 != 0o600:
                os.chmod(self.path, 0o600)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS processes (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    execution_id TEXT, record TEXT NOT NULL, output BLOB NOT NULL DEFAULT X'',
                    output_start INTEGER NOT NULL DEFAULT 0, poll_offset INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS processes_session ON processes(session_id);
                CREATE INDEX IF NOT EXISTS processes_execution ON processes(execution_id);
                CREATE TABLE IF NOT EXISTS process_commands (
                    id TEXT PRIMARY KEY, process_id TEXT NOT NULL, kind TEXT NOT NULL,
                    input TEXT, status TEXT NOT NULL, error TEXT, created_at REAL NOT NULL
                );
            """ + _OUTPUT_TABLE.format(blob="BLOB"))
        # A chmod is a file event even when the mode stays the same, and
        # the Worker announces events on this file to every window
        # (record_changes.py): only a wrong mode is corrected.
        made = self.path.stat()
        if os.name == "posix" and made.st_mode & 0o777 != 0o600:
            os.chmod(self.path, 0o600)
        _SCHEMA_READY[str(self.path)] = (made.st_ino, made.st_dev)

    def _begin_immediate(self, db) -> None:
        if self._rel is None:
            db.execute("BEGIN IMMEDIATE")

    def _order_col(self) -> str:
        return "seq" if self._is_pg else "rowid"

    def _json_text(self, field: str) -> str:
        return f"(record::jsonb)->>'{field}'" if self._is_pg else f"json_extract(record,'$.{field}')"

    def _json_num(self, field: str) -> str:
        return f"((record::jsonb)->>'{field}')::double precision" if self._is_pg else f"json_extract(record,'$.{field}')"

    @contextmanager
    def connect(self):
        if self._rel is not None:
            with self._rel.transaction():
                yield self._rel
            return
        with self._kept_lock:
            if self._holds:
                db = self._kept_connection()
                try:
                    with db:
                        yield db
                except sqlite3.Error:
                    self._close_kept()  # the next operation starts from a new one
                    raise
                return
        db = self._open()
        try:
            with db:
                yield db
        finally:
            db.close()

    def _open(self) -> sqlite3.Connection:
        # A kept connection serves the supervisor's loop and the thread that
        # stores output, one at a time (``_kept_lock``).
        db = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            _use_wal(db)
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=15000")
        except BaseException:
            db.close()
            raise
        return db

    def _kept_connection(self) -> sqlite3.Connection:
        """The connection kept open, or a new one when the file is another by
        now: what is written into a deleted file is seen by nobody."""
        try:
            info = self.path.stat()
            file = (info.st_ino, info.st_dev)
        except OSError:
            file = None
        if self._kept is None or file is None or file != self._kept_file:
            self._close_kept()
            self._kept = self._open()
            made = self.path.stat()
            self._kept_file = (made.st_ino, made.st_dev)
        return self._kept

    def _close_kept(self) -> None:
        db, self._kept = self._kept, None
        if db is not None:
            db.close()

    @contextmanager
    def held(self):
        """One connection for every operation of this store until the block ends."""
        with self._kept_lock:
            self._holds += 1
        try:
            yield self
        finally:
            self.release()

    def release(self) -> None:
        """Give up one hold on the connection; the last one closes it."""
        with self._kept_lock:
            self._holds = max(0, self._holds - 1)
            if not self._holds:
                self._close_kept()

    def create(self, *, session_id, execution_id, tool_call_id, command, cwd, backend_id,
               tty=False, sandboxed=False):
        # ``background``: a command call returned while this was still running.
        # ``reported``: the agent has seen its exit, so no exit notice is due.
        record = dict(id=uuid.uuid4().hex, session_id=session_id, execution_id=execution_id,
                      tool_call_id=tool_call_id, command=command, cwd=cwd, backend_id=backend_id,
                      status="starting", started_at=time.time(), ended_at=None, pid=None,
                      exit_code=None, truncated=False, supervisor_pid=None,
                      # ``supervisor_identity`` is what earlier versions
                      # compared with the text of ps. It stays empty, so that
                      # one of them goes by the pid alone.
                      supervisor_identity=None, supervisor_start=None, pid_identity=None, lost_at=None,
                      tty=bool(tty), sandboxed=bool(sandboxed), background=False,
                      reported=False, last_used=time.time(),
                      # Processes that ran apart from the command and went on
                      # after it ended (Windows; ``supervisor.py``).
                      detached=0,
                      # The supervisor's doorbell (``channel.py``); private,
                      # never in ``public_record``.
                      notify_port=None, notify_token=None)
        with self.connect() as db:
            db.execute("INSERT INTO processes(id,session_id,execution_id,record) VALUES(?,?,?,?)",
                       (record["id"], session_id, execution_id, json.dumps(record)))
        return record

    def get(self, process_id):
        with self.connect() as db:
            row = db.execute("SELECT record FROM processes WHERE id=?", (process_id,)).fetchone()
        return None if row is None else json.loads(row[0])

    def live_supervisors(self):
        """``(id, supervisor_pid, its recorded identity)`` of every live record
        whose supervisor has said who it is."""
        sup_pid = self._json_text("supervisor_pid")
        sup_ident = f"COALESCE({self._json_text('supervisor_start')}, {self._json_text('supervisor_identity')})"
        status_expr = self._json_text("status")
        with self.connect() as db:
            rows = db.execute(
                f"SELECT id, {sup_pid}, {sup_ident}"
                f" FROM processes WHERE {status_expr} IN ('starting','running','stopping')"
                f" AND {sup_pid} IS NOT NULL").fetchall()
        return [(row[0], int(row[1]), row[2]) for row in rows]

    def supervisor_ended(self, process_id, supervisor_pid) -> bool:
        """The supervisor ``supervisor_pid`` ended. A record it left live
        turns ``unknown``: nobody saw how its command ended. Whether it did."""
        with self.connect() as db:
            self._begin_immediate(db)
            row = db.execute("SELECT record FROM processes WHERE id=?", (process_id,)).fetchone()
            if row is None:
                return False
            record = json.loads(row[0])
            if record["status"] not in LIVE or record.get("supervisor_pid") != supervisor_pid:
                return False
            record.update(status="unknown", ended_at=None, lost_at=time.time())
            db.execute("UPDATE processes SET record=? WHERE id=?", (json.dumps(record), process_id))
        return True

    def supervisor_found(self, process_id, supervisor_pid, identity=None) -> None:
        """The supervisor ``supervisor_pid`` runs after all: a record that
        turned ``unknown`` is running again. ``identity`` is what it reads as now."""
        with self.connect() as db:
            self._begin_immediate(db)
            row = db.execute("SELECT record FROM processes WHERE id=?", (process_id,)).fetchone()
            record = json.loads(row[0]) if row is not None else {}
            if record.get("status") not in ACTIVE or record.get("supervisor_pid") != supervisor_pid:
                return
            found = {**record, **({"supervisor_start": identity, "supervisor_identity": None} if identity else {})}
            if record["status"] == "unknown":
                found.update(status="running", lost_at=None)
            if found != record:
                db.execute("UPDATE processes SET record=? WHERE id=?", (json.dumps(found), process_id))

    def lost_supervisors(self, lost_before=None):
        """The ``unknown`` records that name a supervisor, or those lost before a time."""
        with self.connect() as db:
            rows = db.execute(
                f"SELECT record FROM processes WHERE {self._json_text('status')}='unknown'"
                f" AND {self._json_text('supervisor_pid')} IS NOT NULL"
                + ("" if lost_before is None else f" AND {self._json_num('lost_at')} < ?"),
                () if lost_before is None else (lost_before,)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def update(self, process_id, **fields):
        with self.connect() as db:
            self._begin_immediate(db)
            row = db.execute("SELECT record FROM processes WHERE id=?", (process_id,)).fetchone()
            if row is None:
                raise KeyError("managed process not found")
            record = json.loads(row[0])
            record.update(fields)
            db.execute("UPDATE processes SET record=? WHERE id=?", (json.dumps(record), process_id))
        return record

    def list(self, session_id=None, execution_ids=()):
        ord_col = self._order_col()
        with self.connect() as db:
            if session_id is None:
                rows = db.execute(f"SELECT record FROM processes ORDER BY {ord_col} DESC").fetchall()
            else:
                ids = tuple(execution_ids)
                suffix = " OR execution_id IN (" + ",".join("?" for _ in ids) + ")" if ids else ""
                rows = db.execute(f"SELECT record FROM processes WHERE session_id=?{suffix} ORDER BY {ord_col} DESC",
                                  (session_id, *ids)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def list_live(self, session_ids):
        """The records of these conversations whose command is still going, newest first."""
        ids = tuple(session_ids)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT record FROM processes WHERE session_id IN ({','.join('?' for _ in ids)})"
                f" AND {self._json_text('status')} IN ('starting','running','stopping')"
                f" ORDER BY {self._order_col()} DESC", ids).fetchall()
        return [json.loads(row[0]) for row in rows]

    def live_count(self, session_id):
        status_expr = self._json_text("status")
        with self.connect() as db:
            return db.execute(
                f"SELECT COUNT(*) FROM processes WHERE session_id=? AND {status_expr}"
                " IN ('starting','running','stopping')", (session_id,)).fetchone()[0]

    def unreported_exits(self):
        """Background commands that ended on their own and whose exit no reply has shown."""
        bg_expr = self._json_text("background")
        rep_expr = self._json_text("reported")
        st_expr = self._json_text("status")
        ord_col = self._order_col()
        bg_cmp = f"({bg_expr} IN ('true', '1'))" if self._is_pg else f"({bg_expr}=1)"
        rep_cmp = f"({rep_expr} IN ('false', '0') OR {rep_expr} IS NULL)" if self._is_pg else f"({rep_expr}=0)"
        with self.connect() as db:
            rows = db.execute(
                f"SELECT record FROM processes WHERE {bg_cmp}"
                f" AND {rep_cmp}"
                f" AND {st_expr} IN ('exited','failed') ORDER BY {ord_col}").fetchall()
        return [json.loads(row[0]) for row in rows]

    def append_output(self, process_id, chunk: bytes) -> bool:
        """Store more output; false when the record is gone.

        Rows stored before stay as they are: only the last one is read, and
        written again while it is short or its line is unfinished, because
        that line can still be redrawn.
        """
        from . import progress

        with self.connect() as db:
            self._begin_immediate(db)
            row = db.execute("SELECT record,poll_offset FROM processes WHERE id=?", (process_id,)).fetchone()
            if row is None:
                return False
            last = db.execute("SELECT position,body FROM process_output WHERE process_id=?"
                              " ORDER BY position DESC LIMIT 1", (process_id,)).fetchone()
            at, kept, before = 0, b"", 0
            if last is not None:
                at, body = last[0], bytes(last[1])
                before = at + len(body)
                if is_open(body):
                    line = body.rfind(b"\n") + 1
                    kept, chunk = body[:line], body[line:] + chunk
                else:
                    at += len(body)
            stored = chunk
            if b"\r" in chunk:
                # Stored as a terminal shows it. A reader that stopped inside
                # a redrawn line gets the line again.
                line_at, read = at + len(kept), row[1]
                stored, mapped = progress.collapse(chunk, read - line_at if read > line_at else None)
                if mapped is not None and line_at + mapped != read:
                    db.execute("UPDATE processes SET poll_offset=? WHERE id=?", (line_at + mapped, process_id))
            if last is not None and last[0] == at:
                db.execute("DELETE FROM process_output WHERE process_id=? AND position=?", (process_id, at))
            for piece in pieces(kept + stored):
                db.execute("INSERT INTO process_output(process_id,position,body) VALUES(?,?,?)",
                           (process_id, at, piece))
                at += len(piece)
            record = json.loads(row[0])
            if at > HEAD_BYTES + TAIL_BYTES + TRIM_STEP_BYTES and at // TRIM_STEP_BYTES != before // TRIM_STEP_BYTES:
                db.execute("DELETE FROM process_output WHERE process_id=? AND position>=?"
                           " AND position+length(body)<=?", (process_id, HEAD_BYTES, at - TAIL_BYTES))
                record["truncated"] = True
            record["progress"] = progress.merge(record.get("progress"), progress.latest(chunk))
            record["last_line"] = progress.last_line(stored) or record.get("last_line")
            db.execute("UPDATE processes SET record=? WHERE id=?", (json.dumps(record), process_id))
        return True

    def _output_from(self, db, process_id, start: int = 0) -> tuple[bytes, int, int, int]:
        """``(output from start on, its end, bytes missing in it, the reader's place)``;
        a ``start`` below zero is the reader's place."""
        row = self._output_row(db, process_id)
        read = row[2]
        start = read if start < 0 else start
        return (*assemble(self._kept_rows(db, process_id, row, start), start), read)

    @staticmethod
    def _output_row(db, process_id):
        """``(output an earlier supervisor writes, its position, the reader's place)``."""
        row = db.execute("SELECT output,output_start,poll_offset FROM processes WHERE id=?", (process_id,)).fetchone()
        if row is None:
            raise KeyError("managed process not found")
        return row

    @staticmethod
    def _kept_rows(db, process_id, row, start: int) -> list[tuple[int, bytes]]:
        """The stored rows that reach past ``start``, in order."""
        rows = db.execute("SELECT position,body FROM process_output WHERE process_id=?"
                          " AND position+length(body)>? ORDER BY position", (process_id, start)).fetchall()
        kept = [(item[0], bytes(item[1])) for item in rows]
        earlier = bytes(row[0])
        if earlier and row[1] + len(earlier) > start:
            kept.insert(0, (row[1], earlier))
        return kept

    def output_since(self, process_id, start: int = 0) -> Increment:
        """The kept output from ``start`` on, for a reader that holds what came
        before (``Increment.next`` of its last reading). A ``start`` this output
        does not have is answered from the beginning; ``Increment.start`` says so."""
        with self.connect() as db:
            row = self._output_row(db, process_id)
            last = db.execute("SELECT position,body FROM process_output WHERE process_id=?"
                              " ORDER BY position DESC LIMIT 1", (process_id,)).fetchone()
            if last is not None:
                settled = redrawn_from(last[0], bytes(last[1]))
            else:
                # An earlier supervisor writes its output again whole, so its
                # last line can change at any length.
                settled = row[1] + bytes(row[0]).rfind(b"\n") + 1
            start = start if 0 <= start <= settled else 0
            return increment(self._kept_rows(db, process_id, row, start), start, settled)

    def output(self, process_id, *, poll=False, last: int | None = None):
        """The kept output as text, or with ``last`` its end of about that many bytes.

        ``poll`` gives what the agent has not read yet and counts it as read.
        """
        if poll:
            return self.take(process_id)[0].decode("utf-8", errors="replace")
        with self.connect() as db:
            start = 0
            if last is not None:
                end = db.execute("SELECT MAX(position+length(body)) FROM process_output WHERE process_id=?",
                                 (process_id,)).fetchone()[0] or 0
                start = max(0, end - last)
            output, _end, _missing, _read = self._output_from(db, process_id, start)
        return output.decode("utf-8", errors="replace")

    def take(self, process_id):
        """Output the agent has not read yet, and how many bytes of it were not kept.

        While the command runs, a UTF-8 character of which only the first
        bytes have arrived stays unread, so the next read has all of it.
        """
        from .progress import unfinished_character

        with self.connect() as db:
            self._begin_immediate(db)
            output, end, missing, read = self._output_from(db, process_id, -1)
            if held := unfinished_character(output):
                row = db.execute("SELECT record FROM processes WHERE id=?", (process_id,)).fetchone()
                if json.loads(row[0])["status"] in LIVE:
                    output, end = output[:-held], end - held
            if end != read:
                db.execute("UPDATE processes SET poll_offset=? WHERE id=?", (end, process_id))
        return output, missing

    def command(self, process_id, kind, text=None):
        if kind not in COMMAND_KINDS:
            raise ValueError("invalid process control")
        if text is not None and len(text.encode("utf-8")) > MAX_INPUT_BYTES:
            raise ValueError("process input exceeds 64 KiB")
        command_id = uuid.uuid4().hex
        with self.connect() as db:
            self._begin_immediate(db)
            row = db.execute("SELECT record FROM processes WHERE id=?", (process_id,)).fetchone()
            if row is None:
                raise KeyError("managed process not found")
            current_status = json.loads(row[0])["status"]
            if current_status == "unknown":
                raise RuntimeError("process supervisor unavailable; process exit is unconfirmed")
            if current_status not in LIVE:
                if kind == "stop":
                    return None
                raise RuntimeError("managed process is not running")
            pending = db.execute("SELECT COUNT(*) FROM process_commands WHERE process_id=? AND status='pending'",
                                 (process_id,)).fetchone()[0]
            if pending >= 32:
                raise RuntimeError("managed process command queue is full")
            db.execute("INSERT INTO process_commands VALUES(?,?,?,?,?,?,?)",
                       (command_id, process_id, kind, text, "pending", None, time.time()))
        return command_id

    def commands(self, process_id):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM process_commands WHERE process_id=? AND status='pending' ORDER BY created_at", (process_id,)).fetchall()]

    def acknowledge(self, command_id, error=None):
        with self.connect() as db:
            db.execute("UPDATE process_commands SET status=?,error=?,input=NULL WHERE id=?",
                       ("failed" if error else "applied", error, command_id))

    def command_result(self, command_id):
        with self.connect() as db:
            row = db.execute("SELECT status,error FROM process_commands WHERE id=?", (command_id,)).fetchone()
            return dict(row) if row else None

    def prune(self, now=None):
        """Drop records past retention, with their output and commands.

        An ``unknown`` record whose supervisor still answers is running, not
        past retention. Asked before the transaction: it waits for a reply.
        """
        from .record_changes import find_supervisor

        cutoff = (now or time.time()) - RETENTION_SECONDS
        for record in self.lost_supervisors(lost_before=cutoff):
            find_supervisor(self, record)
        st_expr = self._json_text("status")
        ended_expr = self._json_num("ended_at")
        lost_expr = self._json_num("lost_at")
        with self.connect() as db:
            self._begin_immediate(db)
            ids = [row[0] for row in db.execute(
                f"SELECT id FROM processes WHERE"
                f" ({st_expr} IN ('exited','stopped','failed')"
                f"  AND {ended_expr} < ?)"
                f" OR ({st_expr}='unknown' AND {lost_expr} < ?)",
                (cutoff, cutoff)).fetchall()]
            db.executemany("DELETE FROM process_commands WHERE process_id=?", [(i,) for i in ids])
            db.executemany("DELETE FROM process_output WHERE process_id=?", [(i,) for i in ids])
            db.executemany("DELETE FROM processes WHERE id=?", [(i,) for i in ids])
        return len(ids)

    def remove(self, process_id):
        with self.connect() as db:
            self._begin_immediate(db)
            row = db.execute("SELECT record FROM processes WHERE id=?", (process_id,)).fetchone()
            if row and json.loads(row[0])["status"] in ACTIVE:
                raise RuntimeError("stop the process before removing its record")
            db.execute("DELETE FROM process_commands WHERE process_id=?", (process_id,))
            db.execute("DELETE FROM process_output WHERE process_id=?", (process_id,))
            db.execute("DELETE FROM processes WHERE id=?", (process_id,))


def public_record(record):
    from .presentation import command_display
    from .progress import public
    return {**{key: record.get(key) for key in PUBLIC_FIELDS},
            "can_stop": record["status"] in LIVE,
            "display": command_display(record.get("command") or ""),
            # The page a web preview serves (host/web_preview.py), once its server answers.
            "page": (record.get("preview") or {}).get("url") or None,
            "progress": public(record.get("progress")),
            # The images of a tool call's result, as files of the conversation.
            "images": [{"path": image["path"], "mime": image["mime"]} for image in record.get("images") or ()],
            "last_line": record.get("last_line")}
