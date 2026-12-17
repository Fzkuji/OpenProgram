"""session_db — SessionStore facade.

``SessionDB`` is now an alias for :class:`SessionStore` (see
``openprogram.state.store.session.session_store``). The old SQLite-backed
``DagSessionDB`` is retired; every conversation lives in its project's
folder, ``~/.openprogram/projects/<project-id>/chats/<session_id>/``.

The public method surface used by ``dispatcher``, channels, and the
WebUI is preserved by ``SessionStore`` — same 22 methods, same
semantics. See ``docs/design/memory/git-as-entity-memory.md``.
"""
from __future__ import annotations

from openprogram.state.store.session.session_store import SessionStore, default_store


SessionDB = SessionStore


def default_db() -> SessionStore:
    """Use the active Context store, or the process-wide conversation store."""
    from openprogram.runtime.context.scope import current_context
    context = current_context()
    if context is not None and context.store is not None:
        return context.store.store
    return default_store()


def turn_store(session_id: str) -> SessionStore:
    """The store a turn of ``session_id`` reads and writes: the bound Context's, or the default."""
    from openprogram.runtime.context.scope import _current_context
    current = _current_context.get()
    if current is not None and current.store is not None:
        if current.session_id != session_id:
            raise ValueError('Context belongs to a different session.')
        return current.store.store
    return default_db()


def bound_turn_store(session_id: str) -> SessionStore | None:
    """The turn store, or None for a standalone run that bound none.

    A script's run keeps its conversation in memory; it has no record in
    the host's store and must not open it.
    """
    from openprogram.runtime.context.scope import _current_context
    from openprogram.state.standalone import is_standalone_run
    current = _current_context.get()
    if is_standalone_run() and (current is None or current.store is None):
        return None
    return turn_store(session_id)


__all__ = ["SessionDB", "bound_turn_store", "default_db", "turn_store"]
