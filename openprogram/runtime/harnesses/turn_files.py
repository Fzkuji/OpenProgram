"""What an outside agent's turn changes in the files.

The agent's tools run in its own process, so nothing here sees an edit. The
folder it works in is recorded when the turn starts and again when it ends,
however it ends, and what differs is recorded like the changes of a command.

The snapshot is taken while the engine prepares the turn. An engine calls
:func:`ready` with the folder the agent works in, just before the agent gets
the message, and :func:`goes_on` when it knows that work of the agent outlives
the turn.
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from typing import Any, Callable, Iterator, Optional

_log = logging.getLogger(__name__)

#: How long the first turn in a project waits for the first copy of its files.
FIRST_COPY_SECONDS = 2.0
#: How long after a stopped or failed turn the files are recorded once more, for an agent that ends its work late.
STOPPED_SECONDS = 5.0


class _TurnFiles:
    def __init__(self, tool: str) -> None:
        self.tool = tool
        self.folder: Optional[str] = None
        self.state: Optional[dict[str, Any]] = None
        self.goes_on = False
        self._taking: Optional[threading.Thread] = None

    def take(self, folder: str) -> None:
        self.folder = folder
        self._taking = threading.Thread(target=copy_context().run, args=(self._take, folder),
                                        name="snapshot-before-a-turn", daemon=True)
        self._taking.start()

    def _take(self, folder: str) -> None:
        from openprogram.state.store.snapshot.checkpoint.helpers import prepare_bash_checkpoint
        from openprogram.state.worktree.context import current_worktree_path

        self.state = prepare_bash_checkpoint(
            folder, worktree=current_worktree_path(), tool=self.tool, wait=FIRST_COPY_SECONDS)

    def taken(self) -> None:
        if self._taking is not None:
            self._taking.join()

    def record(self, still_running: bool) -> None:
        from openprogram.state.store.snapshot.checkpoint.helpers import record_bash_mutations

        self.taken()
        state, self.state = self.state, None
        record_bash_mutations(self.folder, state, still_running=still_running, tool=self.tool)


_current: ContextVar[Optional[_TurnFiles]] = ContextVar("outside_agent_turn_files", default=None)


@contextmanager
def recorded(req: Any, tool: str, stopped: Callable[[], bool]) -> Iterator[None]:
    """Record the files that change while the block runs one turn of an outside agent."""
    files = _TurnFiles(tool)
    folder = _folder_of(req)
    if folder is not None:
        files.take(folder)
    token = _current.set(files)
    finished = False
    try:
        yield
        finished = not stopped()
    finally:
        _current.reset(token)
        files.record(files.goes_on)
        if files.goes_on and not finished:
            # What the person changes before the next turn is not the agent's.
            later = threading.Timer(STOPPED_SECONDS, _record_the_rest, (req.session_id,))
            later.daemon = True
            later.start()


def _record_the_rest(session_id: str) -> None:
    from openprogram.runtime.conversation.turn_runtime.finalize import record_left_running

    record_left_running(session_id, last=True)


def ready(folder: Optional[str]) -> None:
    """Wait until the files are recorded; ``folder`` is where the agent works, when the engine knows it.

    That is another folder than the conversation's where a thread of the
    agent goes on in the one it was made in.
    """
    files = _current.get()
    if files is None:
        return
    files.taken()
    if folder and os.path.isdir(folder) and not _covers(files, folder):
        files.record(False)
        files.take(folder)
        files.taken()


def goes_on(whether: bool = True) -> None:
    """Whether the agent still works when its turn is over: what it changes later is recorded too."""
    files = _current.get()
    if files is not None:
        files.goes_on = whether


def _covers(files: _TurnFiles, folder: str) -> bool:
    """Whether what is recorded holds ``folder``: a snapshot that of its project, a scan its own folder."""
    from openprogram.host._platform.filesystem import resolved_path, under

    name = lambda path: os.path.normcase(resolved_path(path))
    if files.folder is not None and name(files.folder) == name(folder):
        return True
    point = (files.state or {}).get("snapshot")
    return point is not None and under(name(folder), name(point.root))


def _folder_of(req: Any) -> Optional[str]:
    """The folder of the conversation, when it is on this computer."""
    try:
        from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for

        folder = runtime_location_for(req.session_id, branch_id=getattr(req, "branch_id", None)).get("workdir")
    except Exception:  # noqa: BLE001 - the engine names the folder it works in
        _log.debug("workdir not resolved for %s", req.session_id, exc_info=True)
        return None
    return str(folder) if folder and os.path.isdir(str(folder)) else None


__all__ = ["goes_on", "ready", "recorded"]
