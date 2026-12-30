"""Ends the helper processes nobody uses, and makes the passes that are due now and then.

A helper that is kept for longer than five minutes has a row in :data:`HELPERS`.
Its owner knows how long one may stay unused and ends those over it in
``end_idle()``. Only here is it asked whether the computer is short of memory:
then ``end_idle(at_most)`` ends sooner what can be made again without loss.
"""
from __future__ import annotations

import asyncio
from functools import partial
import logging
import sys
import threading

from openprogram.host._platform import background_passes, processes

_log = logging.getLogger(__name__)

LOOK_SECONDS = 300.0
#: How long a helper may stay unused while memory is short. Longer than any request to a language
#: server (30 s) and any rewind of a Claude plan run (10 s), so that nothing at work is ended.
SHORT_OF_MEMORY_SECONDS = 60.0

#: The helpers, the module of their owner, and whether ``end_idle`` takes ``at_most``. An MCP
#: server may hold a page or a login that a new start does not bring back, so it keeps its time.
HELPERS = (
    ("language servers", "openprogram.host.lsp.client", True),
    ("MCP servers", "openprogram.extensions.mcp.registry", False),
    ("containers", "openprogram.host.backend.docker", True),
    ("Claude plan runs", "openprogram.models.gateway.claude_plan.plan", True),
)


def _end_idle(owner: str, at_most: float | None) -> int:
    module = sys.modules.get(owner)
    if module is None:  # Nothing was started, and loading the MCP SDK for the question costs memory.
        return 0
    ended = module.end_idle() if at_most is None else module.end_idle(at_most)
    return len(asyncio.run(ended) if asyncio.iscoroutine(ended) else ended)


def _worktrees() -> int:
    from openprogram.state.worktree.manager import get_manager

    return len(get_manager().gc_abandoned_worktrees())


def _approvals() -> int:
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.permissions.approvals import escalation
    from openprogram.state.paths import get_state_dir

    if (escalation._DEFAULT_ROUTER is None
            and not (get_state_dir() / "run-state" / "approval_escalations.db").exists()):
        return 0
    return len(escalation.get_approval_escalation_router().evaluate_due_escalations(store=default_store()))


def _mcp_sign_ins() -> int:
    from openprogram.extensions.mcp.config import get_tokens_dir

    if not any(get_tokens_dir().glob("*.json")):
        return 0
    from openprogram.extensions.mcp.token_storage import refresh_all_expiring_mcp_tokens

    return int(refresh_all_expiring_mcp_tokens()["refreshed"])


def _sandboxes() -> int:
    from openprogram.operations import sandbox_manager
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    if (sandbox_manager._DEFAULT_MANAGER is None
            and not (get_state_dir() / "sandboxes" / "sandboxes.sqlite").exists()
            and configured_relational_dialect() != "postgres"):
        return 0
    return len(sandbox_manager.get_sandbox_manager().reap_expired())


def _compaction_requests() -> int:
    from openprogram.runtime.context.compaction.fork import drop_expired

    return drop_expired()


def _skill_curator() -> int:
    from openprogram.state.settings import setting_value

    if not setting_value("skills.curator_enabled"):
        return 0
    from openprogram.extensions.skills.curator import run_idle_curation_if_due

    return run_idle_curation_if_due()


#: What is looked after at the same times; each owner knows what is due.
PASSES = {
    "abandoned worktrees": _worktrees,
    "due approvals": _approvals,
    "MCP sign-ins": _mcp_sign_ins,
    "expired sandboxes": _sandboxes,
    "compaction requests": _compaction_requests,
    "skill curator": _skill_curator,
}


def look() -> dict[str, int]:
    """Go through both tables once; how many each row took. One that fails is logged and left out."""
    short = processes.memory_is_short()
    if short:
        _log.info("idle reaper: memory is short")
    rows = {name: partial(_end_idle, owner, SHORT_OF_MEMORY_SECONDS if short and sooner else None)
            for name, owner, sooner in HELPERS}
    taken = {}
    for name, call in {**rows, **PASSES}.items():
        try:
            taken[name] = call()
        except Exception:
            _log.warning("idle reaper: %s failed", name, exc_info=True)
            continue
        if taken[name]:
            _log.info("idle reaper: %s: %d", name, taken[name])
    return taken


def _loop(stop: threading.Event) -> None:
    while not background_passes.wait(stop, LOOK_SECONDS):
        look()


_lock = threading.Lock()
_running: tuple[threading.Thread, threading.Event] | None = None


def start_idle_reaper() -> None:
    """Look every :data:`LOOK_SECONDS` in a thread of this process, once however often it is called."""
    global _running
    with _lock:
        if _running is None:
            stop = threading.Event()
            thread = threading.Thread(target=_loop, args=(stop,), daemon=True, name="openprogram-idle-reaper")
            thread.start()
            _running = thread, stop


def stop_idle_reaper(*, timeout_s: float = 2.0) -> None:
    global _running
    with _lock:
        running, _running = _running, None
    if running is not None:
        thread, stop = running
        stop.set()
        thread.join(timeout=timeout_s)
