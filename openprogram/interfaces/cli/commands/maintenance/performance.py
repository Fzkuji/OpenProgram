"""``openprogram performance report`` — the worst of the local performance log.

The Worker and the Web page of this profile write long animation frames,
event-loop lag and slow replies to ``logs/performance.jsonl``
(``openprogram.operations.diagnostics.performance_log``); this prints the groups
that cost the most over the last days. Script positions are mapped through
the source maps of a source checkout (``apps/web/out-maps``) or of the
development runtime (``runtime/source-maps``); the official App ships none.
Use ``--profile dev`` for the development instance: its deploys are recorded, so
the version that runs is also set beside the days before it.
"""
from __future__ import annotations

from pathlib import Path

from openprogram.host._platform.language import tr


def map_roots() -> list[Path]:
    """Folders that may hold the Web bundle's source maps and chunks."""
    from openprogram.interfaces.server.frontend import out_dir, web_dir
    from openprogram.state.paths import get_state_dir

    return [web_dir() / "out-maps", get_state_dir() / "runtime" / "source-maps", out_dir()]


def _deployed_at() -> float | None:
    """When the running version was deployed; None for a profile without deploys."""
    from openprogram.operations.worker.dev_instance import dev_state_dir, last_deploy
    from openprogram.state.paths import get_state_dir

    if get_state_dir() != dev_state_dir():
        return None
    try:
        return float((last_deploy() or {})["finished_at"])
    except (KeyError, TypeError, ValueError):
        return None


def _cmd_performance(args) -> int:
    from openprogram.operations.diagnostics.performance_comparison import compare
    from openprogram.operations.diagnostics.performance_report import report
    from openprogram.state.paths import get_logs_dir

    verb = getattr(args, "performance_verb", None)
    if verb not in (None, "report"):
        return 2
    days = float(getattr(args, "days", 7.0) or 7.0)
    top = int(getattr(args, "top", 10) or 10)
    execution = getattr(args, "execution", None)
    deployed = None if execution else _deployed_at()
    if deployed is not None:
        print(compare(get_logs_dir(), deployed, days=days, top=min(top, 5)))  # noqa: T201 - command output
    if getattr(args, "since_deploy", False):
        if deployed is None:
            print(tr("No deploy is recorded for this profile, so there is nothing to compare.",  # noqa: T201
                     "这个配置档没有部署记录，因此没有可以比较的内容。"))
        return 0
    text = report(get_logs_dir(), map_roots(), days=days, top=top, execution=execution)
    print(text, end="")  # noqa: T201 - command output
    return 0
