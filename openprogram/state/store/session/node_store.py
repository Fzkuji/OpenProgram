"""What ``Agent`` and ``Context`` use to record and read one session's nodes.

The call core (``openprogram.runtime.agent``) and ``Context`` reach a session
only through a ``NodeStore``: the log files, the in-memory index and the locks
behind it belong to the session store, and changing them changes nothing
above. ``SessionNodeWriter`` is the implementation; ``_store`` in
``openprogram.state.store`` holds the one the current run writes to.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from openprogram.state.store.session.nodes import Call, Graph


@runtime_checkable
class NodeStore(Protocol):
    """The nodes of one session, read and written by id."""

    #: The session these nodes belong to.
    session_id: str
    #: The store that holds every session, this one included.
    store: Any

    def load(self, *, frozen: bool = True) -> Graph:
        """The session's graph. ``frozen=False`` gives the store's own nodes
        instead of copies, for a caller that only reads them, once."""

    def append(self, node: Call, *, create_if_missing: bool = True) -> None:
        """Record a new node. An id that is already stored is left as it is."""

    def update(self, node_id: str, **fields: Any) -> None:
        """Replace fields of a stored node; ``metadata`` is merged into its own."""

    def merge(self, node_id: str, change: Callable[[Call], dict[str, Any] | None]) -> bool:
        """Update a node from what it holds inside the write lock:
        ``change(node)`` returns the fields to write, or None for no change."""

    def has_node(self, node_id: str) -> bool:
        """Whether the session holds this node."""

    def head_id(self) -> str | None:
        """The node the next top-level node follows; None while there is none."""

    def same_session(self, other: object) -> bool:
        """Whether ``other`` reads and writes this same session."""

    def open_child(self, agent_id: str, *, caller: str) -> NodeStore:
        """Create the session of an Agent started by node ``caller``; return its store."""


__all__ = ["NodeStore"]
