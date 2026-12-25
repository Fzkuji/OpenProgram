"""The files that a tool changes without saying which.

The file tools, ``bash`` and the code tools record what they change. An MCP
server's tool, a Program and a tool of a plugin report nothing about files, so
the project is recorded before the first of them in a turn and compared when
the turn ends (``state.store.snapshot.checkpoint.helpers``). A tool that only
reads costs nothing.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

from openprogram.runtime.tool_calls import limits

_OWN_TOOLS = "openprogram.programs.tools."
#: OpenProgram's own tools that write into the project and record nothing.
_OWN_WRITERS = frozenset({"canvas", "image_generate", "terminal_use"})


def changes_files(tool: Any, args: Any) -> bool:
    """Whether a call may change files of the project and does not record it."""
    said = getattr(tool, "_may_change_files", None)
    if said is not None:
        return bool(said)
    module = str(getattr(tool, "_source_module", None) or "")
    if module.startswith(_OWN_TOOLS):
        return tool.name in _OWN_WRITERS
    from_elsewhere = module or any(
        getattr(tool, name, None) for name in ("_mcp_server", "_program_owner", "_package_owner"))
    return bool(from_elsewhere) and not limits.reads_only(tool, args)


class Call:
    """One call while its changes are recorded; ``result`` is what the tool returned."""

    result: Any = None

    @property
    def left(self) -> str | None:
        """The background session in which the tool goes on, or ``None``."""
        details = getattr(self.result, "details", None)
        return details.get("background_session") if isinstance(details, dict) else None


def _helpers() -> Any:
    from openprogram.state.store.snapshot.checkpoint import helpers

    return helpers


async def _prepare(tool: str) -> Any:
    helpers = await asyncio.to_thread(_helpers)
    return await helpers.prepared_in_thread(helpers.prepare_unreported_changes, tool)


def _record(tool: str, before: Any, left: str | None) -> None:
    from openprogram.state.store.snapshot.checkpoint.helpers import record_unreported_changes

    record_unreported_changes(tool, before, left=left)


@contextlib.asynccontextmanager
async def recorded(tool: Any, args: Any) -> AsyncIterator[Call]:
    """Record the files that change while the block runs ``tool``, when the tool does not."""
    call = Call()
    if not changes_files(tool, args):
        yield call
        return
    before = await _prepare(tool.name)
    try:
        yield call
    finally:
        if before is not None or call.left is not None:
            await asyncio.to_thread(_record, tool.name, before, call.left)


__all__ = ["Call", "changes_files", "recorded"]
