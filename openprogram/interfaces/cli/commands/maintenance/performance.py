"""``openprogram performance report`` — the worst of the local performance log.

The Worker and the Web page of this profile write long animation frames,
event-loop lag and slow replies to ``logs/performance.jsonl``
(``openprogram.operations.diagnostics.performance_log``); this prints the groups
that cost the most over the last days. Script positions are mapped through
the source maps of a source checkout (``apps/web/out-maps``) or of the
development runtime (``runtime/source-maps``); the official App ships none.
Use ``--profile dev`` for the development instance.
"""
from __future__ import annotations

from pathlib import Path


def map_roots() -> list[Path]:
    """Folders that may hold the Web bundle's source maps and chunks."""
    from openprogram.interfaces.server.frontend import out_dir, web_dir
    from openprogram.state.paths import get_state_dir

    return [web_dir() / "out-maps", get_state_dir() / "runtime" / "source-maps", out_dir()]


def _cmd_performance(args) -> int:
    from openprogram.operations.diagnostics.performance_report import report
    from openprogram.state.paths import get_logs_dir

    verb = getattr(args, "performance_verb", None)
    if verb not in (None, "report"):
        return 2
    days = float(getattr(args, "days", 7.0) or 7.0)
    top = int(getattr(args, "top", 10) or 10)
    print(report(get_logs_dir(), map_roots(), days=days, top=top), end="")  # noqa: T201 - command output
    return 0
