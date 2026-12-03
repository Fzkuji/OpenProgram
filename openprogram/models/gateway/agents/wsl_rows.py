"""An agent's rows in the WSL distros: one per running distro whose probe
finds the agent's folder or command, and one per distro of a connected row
that has stopped since, shown as last seen and never opened.

After yetone/magpie ``internal/agent/wsl.go`` ``wslAgentsOf`` and
``wslKinds`` (MIT License, Copyright (c) yetone). Each agent with rows in a
distro (agy, miniQ) names its folder under ``$HOME``, its command and the
factory of its row; the distros come from ``wsl.py``. A running distro's
connected row under NAT also asks from inside it whether the gateway
answers there (``wsl.check``, magpie ``wslAgent``'s ``reachFrom`` with
``unreachable``), which starts the search for a WSL via where it doesn't.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any, Callable, Optional

from . import wsl
from .base import Agent


def note(record: dict[str, Any], distro: wsl.Distro) -> None:
    """Keep ``distro`` as it is now in a row's record, for the row to be shown
    once the distro has stopped (a connect's ``Wiring.record``)."""
    record["distro"] = asdict(distro)


def noted(prefix: str) -> dict[str, wsl.Distro]:
    """The distros of the connected rows whose ids begin ``prefix``, as
    noted when they were wired, each taken as stopped."""
    from .. import stash
    found: dict[str, wsl.Distro] = {}
    try:
        records = stash.connected()
    except stash.StashUnreadable:
        return found
    for agent_id, record in records.items():
        if not agent_id.startswith(prefix):
            continue
        data = (record or {}).get("distro") or {}
        try:
            distro = wsl.Distro(**{k: v for k, v in data.items() if k in wsl.Distro.__dataclass_fields__})
        except TypeError:
            continue
        if distro.name:
            distro.running = False
            found[distro.name] = distro
    return found


def reached(row: Agent, distro: wsl.Distro) -> Agent:
    """``row``, of the running ``distro``, with its check telling too when
    nothing answers at the gateway from inside the distro (``wsl.check``)."""
    own = row.check

    def check() -> str:
        said = own() if own is not None else ""
        if said:
            return said
        from ..address import worker_base_url
        return wsl.check(distro, row.name, worker_base_url())

    row.check = check
    return row


def rows(prefix: str, folder: str, command: str, make: Callable[..., Agent],
         stopped: Optional[Callable[[wsl.Distro], Optional[Agent]]] = None) -> list[Agent]:
    """The rows ``make(distro)`` of the running distros that have ``folder``
    under ``$HOME`` or ``command``, and ``stopped(distro)`` (by default
    ``make(distro, live=False)``; ``None`` for no row) of the connected ones
    stopped since; none off Windows."""
    wsl.want(dirs=(folder,), bins=(command,) if command else ())
    if not wsl.on():
        return []
    now = wsl.running()
    out = [reached(make(distro), distro) for distro in now.values() if distro.found(folder, command)]
    for name, distro in noted(prefix).items():
        if name not in now:
            row = stopped(distro) if stopped is not None else make(distro, live=False)
            if row is not None:
                out.append(row)
    return out
