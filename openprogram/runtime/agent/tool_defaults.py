"""Host-declared default toolset for agent calls.

Hosts (conversation turns, Program entries, CLI REPL, MCP turns, agentic tool
subprocesses) explicitly bind a default toolset with :func:`host_tool_default`.
Standalone embedded scripts do not bind a host default, so
:data:`_host_default_toolset` remains ``None`` and model calls default to no
tools unless ``tools=`` or ``toolset=`` is passed explicitly.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_host_default_toolset: ContextVar[str | None] = ContextVar(
    "host_default_toolset",
    default=None,
)


@contextmanager
def host_tool_default(toolset: str | None) -> Iterator[None]:
    """Bind ``toolset`` as the host's default toolset for this context."""
    token = _host_default_toolset.set(toolset)
    try:
        yield
    finally:
        _host_default_toolset.reset(token)


__all__ = ["_host_default_toolset", "host_tool_default"]
