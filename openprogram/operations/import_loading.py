"""How a running worker loads what an import of another agent's setup changed.

``app_import`` writes files. A worker also has servers to start, plugins to
mount and pages to tell: its import route registers that here
(:func:`loads_with`), and ``/import``, which runs in the worker and below
the routes, calls it. In any other process there is nothing to load.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

_load: Optional[Callable[[dict[str, Any]], None]] = None


def loads_with(load: Callable[[dict[str, Any]], None]) -> None:
    global _load
    _load = load


def load(outcome: dict[str, Any]) -> None:
    """``outcome`` is what ``app_import.bring`` or ``app_import.undo`` returned."""
    if _load is not None:
        _load(outcome)
