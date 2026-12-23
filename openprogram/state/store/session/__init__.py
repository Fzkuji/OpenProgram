"""Conversations — one record each, asked and written through ``SessionStore``.

Group ① of ``store/`` (see ``store/README.md``). The record itself is
``store/record``, the list and the search are ``store/catalog``; this package
says what the product stores in them.

Modules:
  * ``session_store``    — SessionStore: the public API and the process-wide
                           ``default_store()`` singleton.
  * ``conversation``     — Conversation: the nodes and fields of one record,
                           read when something asks.
  * ``record_form``, ``record_nodes`` — what a node looks like in the record,
                           reading and writing.
  * ``node_store``       — NodeStore: what Agent and Context may ask of one
                           session's nodes.
  * ``session_node_writer``  — SessionNodeWriter: the NodeStore over a record.
  * ``_message_adapter`` — message-dict ⇄ Call-node translation.
  * ``reading/search``   — cross-session message search.

Importable straight from this sub-package, e.g.
``from openprogram.state.store.session import SessionStore``.
"""
from .node_store import NodeStore
from .session_node_writer import SessionNodeWriter
# Provenance read-layer — the LLM-free seam memory maps from (cheap to
# import: only pulls in the node schema, already loaded).
from .reading.provenance import (
    Provenance,
    iter_nodes_since,
    node_provenance,
    project_commits,
    session_project_id,
)


def __getattr__(name):
    # Lazy: SessionStore + default_store pull in session_store (and thus
    # the heavier import chain) only when actually referenced.
    if name == "SessionStore":
        from .session_store import SessionStore as _S
        return _S
    if name == "default_store":
        from .session_store import default_store as _ds
        return _ds
    raise AttributeError(name)


__all__ = [
    "NodeStore",
    "SessionNodeWriter",
    "SessionStore",
    "default_store",
    "Provenance",
    "iter_nodes_since",
    "node_provenance",
    "project_commits",
    "session_project_id",
]
