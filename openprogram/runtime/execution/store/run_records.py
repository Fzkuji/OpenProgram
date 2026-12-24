"""Where the rows of the run tables are kept.

The rows of a conversation's runs are values of its record
(``state/store/record/run_rows.py``), written in one transaction with the
messages they belong to. The catalog says which conversation an execution
belongs to and which conversations have something unfinished. Workflow
revisions and budget scopes belong to no conversation: they are lines of
``revisions.jsonl``, which cannot be derived from anything else and therefore
is not part of the catalog.

docs/reference/design/runtime/session/storage.html
"""
from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import O_BINARY, replace_file
from openprogram.host._platform.locking import advisory_lock
from openprogram.state.store.record.database import database_path, flush_file
from openprogram.state.store.record.record import RECORD, folder_name
from openprogram.state.store.record.run_rows import RunWrite

#: How long a change of a run waits for another process that writes the same conversation. All run tables wait
#: with it, so it is shorter than the wait of a write that holds up nobody else.
WAIT = 5.0


def encode(value: Any) -> Any:
    return {"$bytes": base64.b64encode(value).decode("ascii")} if isinstance(value, (bytes, memoryview)) else value


def decode(value: Any) -> Any:
    return base64.b64decode(value["$bytes"]) if isinstance(value, dict) and "$bytes" in value else value


def _content(path: str) -> tuple[int, int, int] | None:
    try:
        status = os.stat(path)
    except FileNotFoundError:
        return None
    return status.st_ino, status.st_size, status.st_mtime_ns


class RunRecords:
    """The records of one profile, or of a folder of its own, and the ``revisions.jsonl`` beside them."""

    def __init__(self, root: str | os.PathLike[str], *, of_profile: bool = False) -> None:
        self.root = Path(root)
        self._of_profile = of_profile
        self._own: Any = None
        #: The session store of this process that was asked last, and whether it is of this profile. The folder of a
        #: store stays the same, and resolving two paths asks the file system for each part of them.
        self._asked: tuple[Any, bool] = (None, False)

    # -- conversations -----------------------------------------------------------

    @property
    def sessions(self) -> Any:
        """The session store that writes these conversations: the one of this process when it is of the same profile."""
        from openprogram.state.store.session import default_store
        from openprogram.state.store.session.session_store.service import SessionStore

        if self._of_profile:
            of_process = default_store()
            asked, same = self._asked
            if asked is not of_process:
                same = of_process.root_path.resolve().is_relative_to(self.root.resolve())
                self._asked = of_process, same
            if same:
                return of_process
        if self._own is None:
            self._own = SessionStore(self.root / "projects" if self._of_profile else self.root)
        return self._own

    def content_of(self, session_id: str) -> tuple | None:
        """What tells one content of a record from another without opening it; ``None`` when there is no record."""
        path = database_path(os.path.join(self.sessions.conversations_path, folder_name(session_id), RECORD))
        file = _content(path)
        return None if file is None else (file, _content(path + "-wal"))

    def read(self, session_id: str, tables: Any, after: int) -> tuple[int, list[tuple]] | None:
        return self.sessions.read_run_rows(session_id, tables, after)

    def writing(self, session_id: str, after: list[Callable[[], None]], *, durable: bool) -> AbstractContextManager[RunWrite]:
        return self.sessions.writing_run_rows(session_id, after, durable=durable, wait=WAIT)

    def conversation_lock(self, session_id: str, *, timeout: float) -> AbstractContextManager[Any]:
        """The lock under which messages of the conversation change. It is taken before that of the run tables."""
        return self.sessions._conversation_write_lock(session_id, timeout=timeout)  # noqa: SLF001

    def holds_conversation(self, session_id: str) -> bool:
        """Whether this thread has that lock."""
        return self.sessions._session_lock(session_id).held_by_current_thread()  # noqa: SLF001

    def session_of(self, execution_id: str) -> str | None:
        """The conversation of an execution, as the catalog knows it."""
        return self.sessions.catalog.conversation_of(execution_id)

    def left_open(self) -> list[str]:
        """The conversations whose runs a start has to read."""
        return self.sessions.catalog.with_runs()

    def session_gone(self, session_id: str) -> bool:
        """Whether the owner deleted the conversation."""
        from openprogram.state.store.session.files.placement import is_deleted

        return is_deleted(self.sessions.root_path, session_id)

    @property
    def conversations_path(self) -> Path:
        """Where the records of the conversations are."""
        return self.sessions.conversations_path

    # -- what belongs to no conversation -------------------------------------------

    @property
    def global_path(self) -> Path:
        return self.root / "revisions.jsonl"

    def global_lock(self) -> AbstractContextManager[Any]:
        """One process at a time adds lines or writes the file anew."""
        self.root.mkdir(parents=True, exist_ok=True)
        return advisory_lock(self.global_path.with_name(self.global_path.name + ".lock"))

    def global_content(self) -> tuple[int, int] | None:
        """The file and its length."""
        try:
            status = os.stat(self.global_path)
        except FileNotFoundError:
            return None
        return status.st_ino, status.st_size

    def read_global(self, start: int = 0) -> tuple[int, list[dict]]:
        """The rows of the whole lines behind ``start``, and where they end."""
        try:
            with open(self.global_path, "rb") as file:
                file.seek(start)
                content = file.read()
        except FileNotFoundError:
            return 0, []
        whole = content[:content.rfind(b"\n") + 1]
        rows: list[dict] = []
        for line in whole.split(b"\n"):
            if line:
                try:
                    rows += json.loads(line).get("rows") or []
                except ValueError:
                    continue    # a writer stopped inside this line, and the next one closed it
        return start + len(whole), rows

    def append_global(self, rows: list[dict]) -> None:
        """Add one line, on the disk when this returns. Inside :meth:`global_lock`."""
        data = _line(rows)
        with open(self.global_path, "ab+") as file:
            if file.tell():
                file.seek(-1, os.SEEK_END)
                if file.read(1) != b"\n":
                    data = b"\n" + data
            file.write(data)
            file.flush()
            flush_file(file.fileno())

    def rewrite_global(self, rows: Iterator[dict]) -> None:
        """Replace the file by one line for each row. Inside :meth:`global_lock`."""
        new = self.global_path.with_name(self.global_path.name + ".new")
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_BINARY, 0o600), "wb") as file:
            for row in rows:
                file.write(_line([row]))
            file.flush()
            flush_file(file.fileno())
        replace_file(new, self.global_path)


def _line(rows: list[dict]) -> bytes:
    return (json.dumps({"rows": rows}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def records_for(path: str | os.PathLike[str]) -> RunRecords:
    """The conversations of the profile for the path of its run state; for any other path a folder of its own."""
    from openprogram.state.paths import get_run_state_path

    path = Path(path)
    if path.resolve() == get_run_state_path().resolve():
        return RunRecords(path.parent, of_profile=True)
    return RunRecords(path.with_suffix(".runs"))


__all__ = ["RunRecords", "WAIT", "decode", "encode", "records_for"]
