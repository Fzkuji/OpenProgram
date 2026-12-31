"""Persistent, machine-wide memory for OpenProgram agents.

This package holds both the contract a memory system has to meet and the
shipped implementation of it: a Markdown workspace the model writes and
edits.

    _io.py               owner-only locks, atomic writes, deadline-bounded git
    backend.py           the contract — MemoryBackend
    local_backend.py     the shipped implementation — LocalMemoryBackend
    store.py             where memory lives on disk
    store_migrations.py  one-time legacy workspace migrations
    policy.py            per-execution memory access and spaces
    project_layer.py     a project's own memory, read beside the personal one
    budget.py            per-workspace daily token cap on organizing
    scheduler.py         when reorganizing runs (nightly)
    ingest_state.py      durable idle-watcher ingest state and retry backoff
    session_watcher.py   when a session goes idle
    writing.py           accumulate, write, verify, reorganize
    organizing.py        scoped topic organization
    management/          the write transaction, staging, structure view and verification
    retrieval/           BM25, embedding and hybrid search; layered reads
    markdown/            the topic format — blocks, footnotes, links
    prompts/             what the writer, organizer and verifier are told
    runtime/             node marks, thresholds, derived views, pins, recall usage, writer status
    writer_agent.py      the hook the runtime registers its writer through, and the writer result types

The runtime never names an implementation. It calls ``get_backend()``,
which returns the configured one. Swapping memory systems means writing
a class that satisfies ``MemoryBackend`` and pointing ``get_backend()`` at
it; nothing in the agent loop, the tools, the web UI or the CLI changes.

Storage locations:
- Personal memory (home project): ``<state>/projects/default/memory/``
- Project memory: ``<state>/projects/<project-id>/memory/``
- Agent self-spaces: ``<state>/memory-spaces/agents/<agent-id>/``
"""

from __future__ import annotations

from .backend import (
    MemoryBackend,
    MemoryWriteFailureClassification,
    MemoryWriteFailureCode,
    WriteFailure,
    classify_memory_write_failure,
)

_backend: MemoryBackend | None = None
DISABLED_MESSAGE = "memory is disabled by memory.backend=none"


class _DisabledMemoryBackend(MemoryBackend):
    @property
    def name(self) -> str:
        return "none"

    def reorganize(self, **kwargs) -> dict:
        return {"status": "disabled"}


def is_enabled() -> bool:
    from openprogram.state.user.config import read_config

    return ((read_config().get("memory") or {}).get("backend") != "none")


def get_backend() -> MemoryBackend:
    """The memory system in use.

    Cached: the hooks are called on every turn, and building a backend
    should not be part of that cost.
    """
    global _backend
    if _backend is None:
        if not is_enabled():
            _backend = _DisabledMemoryBackend()
        else:
            from .local_backend import LocalMemoryBackend

            _backend = LocalMemoryBackend()
    from .policy import ScopedBackend, current
    return ScopedBackend(_backend) if current() is not None else _backend


def set_backend(instance: MemoryBackend | None) -> None:
    """Install a different memory system, or reset to the default.

    Exists so a test can substitute one, and so an alternative
    implementation has a supported way in.
    """
    global _backend
    _backend = instance


__all__ = [
    "DISABLED_MESSAGE", "MemoryBackend",
    "MemoryWriteFailureClassification", "MemoryWriteFailureCode",
    "WriteFailure", "classify_memory_write_failure", "get_backend",
    "is_enabled", "set_backend",
]
