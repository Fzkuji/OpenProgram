"""Keep the person's Codex conversations in OpenProgram, linked both ways.

Every conversation the Codex app or the Codex CLI has (``codex_threads``)
becomes an OpenProgram session that runs in Codex: its harness is Codex,
its model the thread's, and its thread record (``harness_threads``) names
the Codex thread with the last message the thread saw, so the next turn
sent here continues the same Codex thread (``thread/resume``) and the app
shows it too. Turns made in the app later are appended here; turns
OpenProgram itself ran on the thread, which Codex also writes to the
rollout, are recognised by their Codex turn id (kept in the record as
``own_turns``) and skipped. Switching the session's harness to OpenProgram
moves the conversation here; what is said in the app still arrives.

A thread OpenProgram's engine started is already a session here: only the
turns made in the app after it was first seen are appended to it.

How threads are read and written is in ``bring``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from . import bring, codex, codex_threads
from .bring import Item
from .codex_live import rollouts
from .model import CODEX, ExternalSession

HARNESS_PROVIDER = "codex-harness"
#: Where a gateway model's thread runs, and the prefix of its model here.
GATEWAY_PROVIDER = "openprogram"
GATEWAY_PREFIX = "openprogram:"


def model_ref(thread: codex_threads.Thread) -> str:
    """The session's model for a thread: Codex's own, or the gateway's."""
    return GATEWAY_PREFIX + thread.model if thread.model and thread.provider == GATEWAY_PROVIDER else thread.model


def item_of(thread: codex_threads.Thread) -> Item:
    """``thread`` as ``bring`` takes it."""
    def read() -> ExternalSession:
        session = codex.parse(thread.path, {thread.id: thread.title} if thread.title else None)
        session.cwd = session.cwd or thread.cwd
        item.originator = item.originator or codex_threads.originator(thread.path)
        return session

    item = Item(CODEX, thread.id, thread.title, thread.cwd, thread.updated_at, read, log=thread.path,
                grown=lambda position: rollouts.read(thread.path, position, title=thread.title, cwd=thread.cwd),
                activity=lambda: rollouts.activity(thread.path), path=str(thread.path), model=model_ref(thread),
                originator=thread.originator)
    item.take_written()
    return item


def threads(home: Optional[Path] = None) -> list[Item]:
    """Every conversation Codex lists."""
    return [item_of(thread) for thread in codex_threads.threads(Path(home or codex.default_home()))]


def sync(*, home: Optional[Path] = None, found: Optional[list[Item]] = None, **how: Any) -> list[dict[str, Any]]:
    """Bring every changed Codex conversation in (``bring.sync``)."""
    return bring.sync(threads(home) if found is None else found, **how)


__all__ = ["GATEWAY_PREFIX", "GATEWAY_PROVIDER", "HARNESS_PROVIDER", "item_of", "model_ref", "sync", "threads"]
