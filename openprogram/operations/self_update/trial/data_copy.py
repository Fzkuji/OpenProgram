"""The data a trial runs on: a sanitized copy of the owner's state.

What is copied is an allowlist, so a new credential file can never slip in the
way it could past a denylist. ``auth/``, ``mcp_tokens/``, ``mcp_servers.json``,
channel state, ``chrome-profile/``, ``runtime/``, ``self-updates/``,
``worktrees/``, logs, recordings and the files applications keep
(``programs/.runtime/files/``, meeting audio among them) are not on it. A fresh
``owner.json`` is generated.

Sanitizing is what stops anything live from repeating: tool paths are absolute
and unaffected by ``HOME``, so on Windows, where no OS sandbox exists, it is
the only thing protecting real project files.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from typing import Any
import uuid

from .fake_model import MODEL_ID, PROVIDER_ID
from openprogram.host._platform.filesystem import (
    PRIVATE_DIRECTORY_MODE, deep_directory, filesystem_path, read_json_or_none, read_only_database_uri,
    write_json_atomic,
)
from openprogram.state.store.record import reading
from openprogram.state.store.record.database import StoreError
from openprogram.state.store.record.record import RECORD, Record, id_of

LAST_USED_KEY = "last_used_model"
DATABASE_LIMIT_BYTES = 4 * 1024 ** 3
SAMPLE_ROWS = 2_000
RECENT_CONVERSATIONS = 3
CONVERSATIONS = "conversations"
DATABASE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
# Top-level entries a trial needs besides databases, the config and conversations.
_COPIED_ENTRIES = (
    "agents", "agents.json", "programs", "programs_meta.json", "functions_meta.json",
    "program-sources.json", "skills", "skills.json", "session_aliases.json", "models",
)
_SKIPPED_SUFFIXES = (".pid", ".port", ".lock", "-wal", "-wal.old", "-shm")
_SKIPPED_NAMES = frozenset({".git", "node_modules", "__pycache__", ".venv"})
_SECRET_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|apikey|secret|password|passwd|token|authorization|cookie|credentials?|"
    r"bearer|private[_-]?key|access[_-]?key|refresh[_-]?token|access[_-]?token)(?:$|[_-])",
    re.IGNORECASE,
)
#: The list and the search index beside the records: the trial makes them from its own records.
DERIVED = frozenset({"catalog.sqlite", "search.sqlite"})
_ACTIVE_JOB_STATUSES = frozenset({"pending", "queued", "running"})
#: The document with the jobs of a conversation (``runtime/jobs/store.py``).
_JOBS = "jobs.json"
_REASON = "self_update_trial_sanitized"
_RESTART_REQUESTED = "execution.restart.requested"
_RESTART_SETTLED = "execution.restart.settled"


class DataCopyError(RuntimeError):
    """The copy cannot be made, and the update stops with this reason."""


@dataclass
class DatabaseCopy:
    name: str
    size_bytes: int
    sampled: bool = False
    full_rows: dict[str, int] = field(default_factory=dict)
    sampled_rows: dict[str, int] = field(default_factory=dict)

    @property
    def scale(self) -> float:
        """How many times larger the real database is than this sample."""
        copied = sum(self.sampled_rows.values())
        return sum(self.full_rows.values()) / copied if self.sampled and copied else 1.0


@dataclass
class CopyReport:
    state_dir: Path
    databases: list[DatabaseCopy] = field(default_factory=list)
    conversations: list[str] = field(default_factory=list)
    sanitized: dict[str, int] = field(default_factory=dict)

    @property
    def sampled(self) -> list[str]:
        return [item.name for item in self.databases if item.sampled]


_SQLITE_HEADER = b"SQLite format 3\x00"


def is_database(path: Path) -> bool:
    return path.suffix.lower() in DATABASE_SUFFIXES


def _is_sqlite_database(path: Path) -> bool:
    try:
        with open(path, "rb") as stream:
            return stream.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


def _backup(source: Path, target: Path) -> None:
    """A consistent copy of a database the live worker is writing."""
    reader = sqlite3.connect(read_only_database_uri(source), uri=True, timeout=30)
    try:
        writer = sqlite3.connect(filesystem_path(target))
        try:
            reader.backup(writer)
        finally:
            writer.close()
    finally:
        reader.close()
    target.chmod(0o600)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _copy_sampled(source: Path, target: Path) -> DatabaseCopy:
    """The schema and the first rows of each table of a database too large to copy."""
    report = DatabaseCopy(source.name, source.stat().st_size, sampled=True)
    reader = sqlite3.connect(read_only_database_uri(source), uri=True, timeout=30)
    writer = sqlite3.connect(filesystem_path(target))
    try:
        writer.execute("PRAGMA foreign_keys = OFF")
        writer.execute(f"PRAGMA user_version = {int(reader.execute('PRAGMA user_version').fetchone()[0])}")
        objects = reader.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END"
        ).fetchall()
        for kind, _name, statement in objects:
            if kind == "table":
                writer.execute(statement)
        virtual = {
            name for kind, name, statement in objects
            if kind == "table" and statement.upper().startswith("CREATE VIRTUAL")
        }
        for kind, name, _statement in objects:
            if kind != "table" or name in virtual or any(name.startswith(f"{other}_") for other in virtual):
                continue
            table = _quote(name)
            report.full_rows[name] = int(reader.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            rows = reader.execute(f"SELECT * FROM {table} LIMIT {SAMPLE_ROWS}").fetchall()
            if rows:
                marks = ",".join("?" * len(rows[0]))
                writer.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
            report.sampled_rows[name] = len(rows)
        for kind, _name, statement in objects:
            if kind != "table":
                writer.execute(statement)
        writer.commit()
    except sqlite3.Error as exc:
        raise DataCopyError(f"migration untested: {source.name} could not be sampled ({exc})") from exc
    finally:
        writer.close()
        reader.close()
    target.chmod(0o600)
    return report


def _copy_databases(source: Path, target: Path, *, limit: int) -> list[DatabaseCopy]:
    """Every top-level database; the largest are sampled until the total fits."""
    found = sorted((path for path in source.iterdir() if path.is_file() and is_database(path) and path.name not in DERIVED),
                   key=lambda path: path.stat().st_size)
    total, whole, sampled = 0, [], []
    for path in found:
        size = path.stat().st_size
        (whole if total + size <= limit else sampled).append(path)
        total += size if total + size <= limit else 0
    reports = []
    for path in whole:
        try:
            _backup(path, target / path.name)
        except sqlite3.Error as exc:
            raise DataCopyError(f"{path.name} could not be copied: {exc}") from exc
        reports.append(DatabaseCopy(path.name, path.stat().st_size))
    reports += [_copy_sampled(path, target / path.name) for path in sampled]
    return reports


def _scrub(value: Any) -> Any:
    """``value`` without any key that holds a credential."""
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()
                if not (isinstance(key, str) and _SECRET_KEY.search(key))}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


def _loopback_provider(model_base_url: str) -> dict[str, Any]:
    return {
        "enabled": True, "source": "custom", "local": True, "label": "Trial", "base_url": model_base_url,
        "models": [{
            "id": MODEL_ID, "name": "Trial model", "provider": PROVIDER_ID, "api": "openai-completions",
            "base_url": model_base_url, "enabled": True, "source": "manual", "input": ["text"],
            "context_window": 200_000, "max_tokens": 4096,
        }],
    }


def _write_config(source: Path, target: Path, model_base_url: str) -> None:
    config = read_json_or_none(source / "config.json")
    config = _scrub(config) if isinstance(config, dict) else {}
    config.pop("hooks", None)
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    providers = {name: value for name, value in providers.items() if isinstance(value, dict)}
    providers[PROVIDER_ID] = _loopback_provider(model_base_url)
    config["providers"] = providers
    config[LAST_USED_KEY] = {"provider": PROVIDER_ID, "model": MODEL_ID}
    execution = config.get("execution") if isinstance(config.get("execution"), dict) else {}
    config["execution"] = {**execution, "auto_resume_window_seconds": 0}
    config.pop("ui", None)  # A saved port must not override the trial's.
    write_json_atomic(target / "config.json", config, ensure_ascii=False, trailing_newline=True, mode=0o600)


def _copy_entry(source: Path, target: Path) -> None:
    if source.is_symlink():
        return
    if source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            if child.name in _SKIPPED_NAMES or (source.name == ".runtime" and child.name == "files"):
                continue  # applications' own files: recordings and documents, not what a trial runs on
            _copy_entry(child, target / child.name)
    elif source.is_file() and not source.name.endswith(_SKIPPED_SUFFIXES):
        target.parent.mkdir(parents=True, exist_ok=True)
        if is_database(source) and _is_sqlite_database(source):
            _backup(source, target)
        else:
            shutil.copy2(source, target)


def _copy_scrubbed_tree(source: Path, target: Path) -> None:
    """Copy a tree, taking credentials out of every JSON file in it."""
    source, target = deep_directory(source), deep_directory(target)
    _copy_entry(source, target)
    if target.is_dir():
        files = [path for path in target.rglob("*.json") if path.is_file()]
    else:
        files = [target] if target.suffix == ".json" and target.is_file() else []
    for path in files:
        value = read_json_or_none(path)
        if value is not None:
            write_json_atomic(path, _scrub(value), ensure_ascii=False, trailing_newline=True, mode=0o600)


def records(state_dir: Path) -> list[Path]:
    """The folders of the conversations in a state directory."""
    return sorted(path.parent for path in (state_dir / CONVERSATIONS).glob(f"[!.]*/{RECORD}"))


def _last_change(folder: Path) -> float:
    """When the record was last written. Its journal is empty while somebody only reads it."""
    times = [0.0]
    for path in (folder / RECORD, folder / f"{RECORD}-wal"):
        try:
            found = path.stat()
        except OSError:
            continue
        if found.st_size:
            times.append(found.st_mtime)
    return max(times)


def recent_conversations(state_dir: Path) -> list[Path]:
    """The conversations a trial copies: the ones written last."""
    return sorted(records(state_dir), key=_last_change, reverse=True)[:RECENT_CONVERSATIONS]


def _copy_projects(source: Path, target: Path) -> None:
    """Project metadata; not project files."""
    from_root, to_root = source / "projects", target / "projects"
    if not from_root.is_dir():
        return
    to_root.mkdir(parents=True, exist_ok=True)
    for entry in from_root.iterdir():
        if entry.is_file():
            _copy_entry(entry, to_root / entry.name)
        elif entry.is_dir() and not entry.name.startswith("."):
            for name in ("project.json", "settings.json"):
                if (entry / name).is_file():
                    _copy_entry(entry / name, to_root / entry.name / name)


def _copy_conversations(source: Path, target: Path) -> list[str]:
    """The most recent conversations, each as it is at one moment while the live worker goes on writing."""
    copied = []
    source, target = deep_directory(source), deep_directory(target)
    for folder in recent_conversations(source):
        place = target / CONVERSATIONS / folder.name
        place.mkdir(parents=True)
        try:
            copied.append(_copy_record(Record(folder), place / RECORD))
        except (StoreError, sqlite3.Error) as exc:
            raise DataCopyError(f"the conversation {folder.name} could not be copied: {exc}") from exc
        for entry in folder.iterdir():
            if not entry.name.startswith("record."):
                _copy_entry(deep_directory(entry), deep_directory(place / entry.name))
    return copied


def _copy_record(record: Record, target: Path) -> str:
    """Copy the record without leaving a file beside it; the id of the conversation."""
    def back_up(connection: sqlite3.Connection) -> str:
        with closing(sqlite3.connect(filesystem_path(target))) as copy:
            connection.backup(copy)
        return reading.item(connection, "field", "id") or id_of(target.parent.name)
    id = record.visit(back_up)
    record.close()
    target.chmod(0o600)
    return id


def _set_agents_model(target: Path) -> None:
    """Every Agent answers from the one loopback model."""
    agents = target / "agents"
    if not agents.is_dir():
        return
    for path in agents.glob("*/agent.json"):
        value = read_json_or_none(path)
        if isinstance(value, dict):
            value["model"] = {"provider": PROVIDER_ID, "id": MODEL_ID}
            write_json_atomic(path, value, ensure_ascii=False, trailing_newline=True, mode=0o600)


def _write_owner(target: Path) -> None:
    write_json_atomic(target / "owner.json", {"version": 1, "principal_id": f"owner/install/{uuid.uuid4().hex[:16]}"}, ensure_ascii=False, trailing_newline=True, mode=0o600)


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table)})")}


def _open_row_endings(now: float) -> tuple:
    """Every kept run row that can be unfinished: (table, count, column, finished values, what ends it)."""
    from openprogram.runtime.execution.attempts import AttemptStatus
    from openprogram.runtime.execution.recovery.effects import TERMINAL_EFFECT_STATUSES
    from openprogram.runtime.execution.model import TERMINAL_COMMAND_STATUSES, TERMINAL_EXECUTION_STATUSES
    from openprogram.runtime.execution.waits import _TERMINAL_WAIT_STATUSES
    from openprogram.runtime.jobs.resource_governance.limits import _NO_TERMINAL_BLOCK

    def values(statuses) -> frozenset:
        return frozenset(status.value for status in statuses)

    def first_set(column: str):
        return lambda row: row.get(column) or now

    return (
        ("executions", "executions", "status", values(TERMINAL_EXECUTION_STATUSES),
         {"status": "interrupted", "reason_code": _REASON, "current_attempt_id": None, "owner_lease_json": "{}",
          "terminal_at": first_set("terminal_at"), "updated_at": now}),
        ("attempts", "attempts", "status", frozenset({AttemptStatus.ENDED.value}),
         {"status": AttemptStatus.ENDED.value, "outcome": _REASON, "ended_at": first_set("ended_at"), "updated_at": now}),
        ("execution_waits", "waits", "status", values(_TERMINAL_WAIT_STATUSES),
         {"status": "cancelled", "claim_owner": None, "claim_expires_at": None,
          "resolved_at": first_set("resolved_at"), "updated_at": now}),
        ("commands", "commands", "status", values(TERMINAL_COMMAND_STATUSES),
         {"status": "rejected", "rejection_code": _REASON, "updated_at": now}),
        ("effects", "effects", "status", values(TERMINAL_EFFECT_STATUSES),
         {"status": "not_committed", "resolved_at": first_set("resolved_at"), "updated_at": now}),
        ("execution_resource_intents", "resource_intents", "state", frozenset({"applied"}),
         {"state": "applied", "claim_owner": None, "claim_expires_at": None, "last_error": _REASON,
          "completed_at": first_set("completed_at"), "updated_at": now}),
        ("job_admissions", "admissions", "state", frozenset({"released"}),
         {"state": "released", "queue_state": "released", "dispatch_ready": 0, **_NO_TERMINAL_BLOCK,
          "owner_instance_id": None, "resume_parent_msg_id": None, "reason_code": _REASON,
          "released_at": first_set("released_at")}),
        ("job_finalizations", "finalizations", "state", frozenset({"completed"}),
         {"state": "completed", "completed_at": first_set("completed_at")}),
        ("usage_reservations", "reservations", "state", frozenset({"released", "settled"}), {"state": "released"}),
    )


def _unsettled_restarts(record: Record) -> list[str]:
    """The keys of restart intents nothing answered, for executions the conversation still has."""
    events = record.items("run.execution_events")
    executions = record.items("run.executions")
    settled = {(row["execution_id"], json.loads(row["payload_json"]).get("request_sequence"))
               for row in events.values() if row["kind"] == _RESTART_SETTLED}
    return [key for key, row in events.items() if row["kind"] == _RESTART_REQUESTED
            and (row["execution_id"], row["sequence"]) not in settled and row["execution_id"] in executions]


def _open_rows(record: Record, endings: tuple) -> Iterator[tuple[str, str, str, dict, dict]]:
    for table, count, column, finished, ending in endings:
        for key, row in record.items(f"run.{table}").items():
            if row.get(column) not in finished:
                yield f"run.{table}", count, key, row, ending


def _known_run_spaces() -> frozenset[str]:
    from openprogram.runtime.execution.store.run_tables import LOGGED_TABLES, MEMORY_TABLES

    return frozenset(f"run.{table}" for table in (*LOGGED_TABLES, *MEMORY_TABLES)) | {"run.turns"}


def _end_conversation(record: Record, counts: Counter[str]) -> None:
    """Nothing in the copied conversation may look like it is still running. Reading it again proves it."""
    # Run state in a form nothing here ends would start again in the trial.
    unknown = {space for space, in record.read(lambda db: db.execute(
        "SELECT DISTINCT space FROM item WHERE space>='run.' AND space<'run/' AND value IS NOT NULL").fetchall())} - _known_run_spaces()
    if unknown:
        raise DataCopyError(f"the copied conversation keeps run state this version cannot end: {', '.join(sorted(unknown))}")
    endings = _open_row_endings(time.time())
    text = record.item("document", _JOBS)
    try:
        jobs = json.loads(text or "null")
    except (TypeError, ValueError) as exc:
        raise DataCopyError(f"the jobs of the copied conversation {record.session_id} cannot be read") from exc
    listed = jobs.get("jobs") if isinstance(jobs, dict) else None
    active = [job for job in listed.values() if isinstance(job, dict) and job.get("status") in _ACTIVE_JOB_STATUSES
              ] if isinstance(listed, dict) else []
    for job in active:
        job.update(status="cancelled", completed_at=job.get("completed_at") or time.time(), error=_REASON)
    with record.write() as w:
        for space, count, key, row, ending in _open_rows(record, endings):
            w.put(space, key, {**row, **{name: value(row) if callable(value) else value for name, value in ending.items()}})
            counts[count] += 1
        for key in _unsettled_restarts(record):
            w.put("run.execution_events", key, None)
            counts["restart_intents"] += 1
        for node, idx in w.sql("SELECT node, idx FROM part WHERE form='open'").fetchall():
            w.close_part(node, idx, attrs={"cut": True})
        for node in record.unfinished():
            w.set(node.n, status="interrupted")
            counts["messages"] += 1
        if active:
            w.put("document", _JOBS, json.dumps(jobs, ensure_ascii=False))
            counts["jobs"] += len(active)
    left = sorted({space for space, *_rest in _open_rows(record, endings)})
    if left or record.unfinished() or _unsettled_restarts(record):
        raise DataCopyError(f"{', '.join(left) or 'a message or a restart intent'} in the copy is still unfinished after sanitizing")


def _sanitize_conversations(target: Path) -> Counter[str]:
    counts: Counter[str] = Counter()
    for folder in records(target):
        record = Record(folder)
        try:
            _end_conversation(record, counts)
        except (StoreError, sqlite3.Error, KeyError, ValueError) as exc:
            raise DataCopyError(f"the copied conversation {folder.name} could not be ended: {exc}") from exc
        finally:
            record.rest()
    return counts


def _copy_revisions(source: Path, target: Path) -> None:
    """The workflow revisions and budget scopes, which belong to no conversation."""
    from openprogram.runtime.execution.store.run_records import RunRecords

    origin = RunRecords(source).global_path
    if origin.is_file():
        shutil.copy2(origin, RunRecords(target).global_path)


def _clear_tables(path: Path, tables: tuple[str, ...]) -> int:
    """Rows that describe processes and operations of the live instance."""
    if not path.is_file():
        return 0
    removed = 0
    connection = sqlite3.connect(path)
    try:
        for table in tables:
            if _table_columns(connection, table):
                removed += connection.execute(f"DELETE FROM {_quote(table)}").rowcount
        connection.commit()
    finally:
        connection.close()
    return removed


def _end_browser_pages(path: Path) -> int:
    """Pages live in the owner's Worker end as its next start ends them, and
    the copy names no Worker, so the trial's first start finds nothing of
    another process to reset and only adds its own mark."""
    from openprogram.host.resources.browser_pages import end_previous_process

    if not path.is_file():
        return 0
    connection = sqlite3.connect(path)
    try:
        if not (_table_columns(connection, "browser_resources") and _table_columns(connection, "browser_resource_control")):
            return 0
        ended = end_previous_process(connection)
        if _table_columns(connection, "browser_resource_meta"):
            connection.execute("DELETE FROM browser_resource_meta WHERE key='incarnation'")
        connection.commit()
        return ended
    finally:
        connection.close()


def sanitize(target: Path) -> dict[str, int]:
    """So that startup recovery, run on this copy, has nothing live to repeat."""
    counts = dict(_sanitize_conversations(target))
    counts["processes"] = _clear_tables(target / "processes.db", ("processes", "process_commands"))
    counts["resources"] = _clear_tables(target / "session-resources.db", ("resource_uses",))
    counts["browser_pages"] = _end_browser_pages(target / "session-resources.db")
    return counts


def copy_state(source: Path, target: Path, *, model_base_url: str,
               database_limit: int = DATABASE_LIMIT_BYTES) -> CopyReport:
    """Make ``target`` the sanitized state directory of a trial."""
    source, target = Path(source), Path(target)
    if not source.is_dir():
        raise DataCopyError(f"state directory not found: {source}")
    target.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    report = CopyReport(target)
    report.databases = _copy_databases(source, target, limit=database_limit)
    _write_config(source, target, model_base_url)
    for name in _COPIED_ENTRIES:
        if (source / name).exists():
            _copy_scrubbed_tree(source / name, target / name)
    _set_agents_model(target)
    _copy_projects(source, target)
    report.conversations = _copy_conversations(source, target)
    _copy_revisions(source, target)
    _write_owner(target)
    report.sanitized = sanitize(target)
    os.chmod(target, 0o700)
    return report


__all__ = ["DERIVED", "CopyReport", "DataCopyError", "DatabaseCopy", "copy_state", "is_database", "recent_conversations",
           "records", "sanitize"]
