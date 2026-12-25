"""``openprogram scheduler-worker`` handler (cron-worker is an alias)."""
from __future__ import annotations

from openprogram.host._platform.language import tr


def _cmd_cron_worker(once: bool, show_list: bool) -> None:
    """Dispatch scheduler-worker subcommand: --list, --once, or run forever."""
    from openprogram.runtime.scheduler.worker import list_next, run_forever, run_once

    if show_list:
        list_next()
        return
    if once:
        fired = run_once()
        print(tr(f"Fired {fired} entr{'y' if fired == 1 else 'ies'}.", f"已触发 {fired} 个任务。"))
        return
    run_forever()
