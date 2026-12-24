"""Collect the profile's shared ``tool_results/`` folder.

A result made inside a conversation keeps its whole text among the files of
that conversation and goes with the node that names it. One made outside any
conversation (an ``openprogram --print`` run without a session) keeps it in the
profile's shared ``tool_results/``. Only the output of that run names it, so it
is removed ``KEPT_SECONDS`` after it was written. While a conversation of an
earlier version still waits for its conversion nothing is removed: the converter
takes over what such a conversation names here.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

_log = logging.getLogger(__name__)

#: How long the whole text of a result is kept.
KEPT_SECONDS = 30 * 24 * 3600
#: How often the Worker collects.
INTERVAL_SECONDS = 24 * 3600
#: The folder a bounded tool result's whole text is kept in.
TOOL_RESULTS_DIRNAME = "tool_results"


def collect(results_dir: Path, *, now: float | None = None) -> list[Path]:
    """Remove the files in ``results_dir`` older than ``KEPT_SECONDS``; what was removed."""
    now = time.time() if now is None else now
    removed: list[Path] = []
    try:
        found = list(results_dir.iterdir())
    except OSError:
        return []
    for path in found:
        try:
            if not path.is_file() or now - path.stat().st_mtime <= KEPT_SECONDS:
                continue
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            # A file another process holds open (Windows) is tried again
            # on the next pass.
            _log.info("tool output collection: %s kept for now", path, exc_info=True)
            continue
        removed.append(path)
    return removed


def collect_profile(waiting: Callable[[Path], object]) -> list[Path]:
    """Collect the shared ``tool_results/`` of this profile, unless a conversation is ``waiting`` in the state directory."""
    from openprogram.state.paths import get_state_dir

    state = Path(get_state_dir())
    return [] if waiting(state) else collect(state / TOOL_RESULTS_DIRNAME)


def start_daily(waiting: Callable[[Path], object], *, first_delay: float = 600.0,
                also: Callable[[], object] | None = None) -> threading.Thread:
    """Collect once a day in the background, the first time after
    ``first_delay`` seconds, and then call ``also``: what else of the
    profile is kept within its limits."""
    def run() -> None:
        time.sleep(first_delay)
        while True:
            try:
                removed = collect_profile(waiting)
                if removed:
                    _log.info("tool output collection removed %d files", len(removed))
            except Exception:  # noqa: BLE001 - the next pass tries again
                _log.warning("tool output collection failed", exc_info=True)
            if also is not None:
                try:
                    also()
                except Exception:  # noqa: BLE001 - as above
                    _log.warning("the daily limits were not applied", exc_info=True)
            time.sleep(INTERVAL_SECONDS)

    thread = threading.Thread(target=run, daemon=True, name="tool-output-collection")
    thread.start()
    return thread


__all__ = ["INTERVAL_SECONDS", "KEPT_SECONDS", "TOOL_RESULTS_DIRNAME", "collect", "collect_profile", "start_daily"]
