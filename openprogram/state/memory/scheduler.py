"""Sleep scheduling — installs a daily background task in the worker.

The worker calls ``start_nightly_reorganizer(...)`` at boot. We spawn a
daemon thread that sleeps until the next 03:00 local time, reorganizes,
and loops. Lightweight; doesn't depend on a cron daemon. Between nights,
``organize_due_spaces`` organizes a memory once enough writes have
gathered there; the idle session watcher calls it after each pass.

Reorganizing rewrites topic files: splitting one that has grown to cover
several subjects, merging paragraphs that say the same thing, repairing
links. Writing only ever makes files longer, so without this a workspace
ends up as one enormous file per subject with its timeline cut to pieces
— the shape that makes ordering and counting questions unanswerable.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta


logger = logging.getLogger(__name__)

_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop_event: threading.Event | None = None


def get_backend():
    from . import get_backend as _resolve

    return _resolve()


def _seconds_until_next_3am() -> float:
    now = datetime.now()
    target = now.replace(hour=3, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def start_nightly_reorganizer(
    *,
    model: str | None = None,             # defaults to the chat agent
    daily_at: int = 3,                    # hour-of-day local
    initial_delay: float | None = None,   # override for tests
) -> threading.Thread | None:
    """Spawn the sleep scheduler thread. Returns the thread or None if disabled.

    Guarded as a single instance per process: repeated calls while the thread
    is alive return the existing thread instead of spawning duplicates.

    ``model`` overrides the reorganizing pass. Left unset, the writer uses
    the default chat agent's provider, model, and existing credential.
    """
    global _thread, _stop_event
    from . import is_enabled

    if not is_enabled():
        logger.info("memory sleep scheduler disabled by memory.backend=none")
        return None
    if os.environ.get("OPENPROGRAM_NO_SLEEP", "").strip() in ("1", "true", "yes"):
        logger.info("memory sleep scheduler disabled by OPENPROGRAM_NO_SLEEP")
        return None

    with _lock:
        if _thread is not None and _thread.is_alive():
            return _thread
        stop = threading.Event()
        _stop_event = stop

        def _loop() -> None:
            delay = (
                initial_delay
                if initial_delay is not None
                else (_seconds_until_next_3am() if daily_at == 3 else _seconds_until(daily_at))
            )
            if stop.wait(max(0.0, delay)):
                return
            while not stop.is_set():
                try:
                    report = reorganize_spaces(model=model)
                    logger.info("memory nightly reorganize done: %s", report)
                except Exception as e:  # noqa: BLE001
                    logger.warning("memory nightly reorganize failed: %s", e)
                if stop.wait(max(0.0, _seconds_until(daily_at))):
                    return

        t = threading.Thread(target=_loop, name="memory-sleep", daemon=True)
        _thread = t
        t.start()
        return t


def stop_nightly_reorganizer(timeout: float = 2.0) -> None:
    """Signal the nightly reorganizer thread to stop and wait briefly for it."""
    global _thread, _stop_event
    with _lock:
        stop, t = _stop_event, _thread
        _stop_event = _thread = None
    if stop is not None:
        stop.set()
    if t is not None and t is not threading.current_thread():
        t.join(timeout=timeout)


def _seconds_until(hour: int) -> float:
    now = datetime.now()
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _agent_spaces():
    """``(agent id, scope)`` for each Agent that writes a space of its own."""
    from openprogram.state.facts.execution import agent_registry
    from .policy import resolve, scope, space_path
    for spec in agent_registry().list_all():
        policy = resolve(spec.id, spec)
        if policy.mode != 'read_write' or policy.write_space != 'self':
            continue
        if not space_path(policy, 'self').is_dir():
            continue
        yield spec.id, scope(policy, space='self')


def reorganize_spaces(*, model=None):
    """Maintain the legacy workspace, writable Agent spaces and project Memory."""
    report = get_backend().reorganize(model=model)
    agent_reports = {}
    for agent_id, space in _agent_spaces():
        try:
            with space:
                agent_reports[agent_id] = get_backend().reorganize(model=model)
        except Exception as exc:  # noqa: BLE001 - one agent space must not stop the rest
            logger.warning("memory reorganize of agent space %s failed: %s", agent_id, exc)
            agent_reports[agent_id] = {"status": "failed", "error": str(exc)}
    projects = reorganize_projects(model=model)
    out = dict(report)
    if agent_reports:
        out["agents"] = agent_reports
    if projects:
        out["projects"] = projects
    return out


def reorganize_projects(*, model=None) -> dict:
    """Reorganize each project's own memory; reports keyed by its folder."""
    from . import project_layer
    reports = {}
    for root in project_layer.project_roots():
        try:
            with project_layer.use(root, write=True):
                reports[str(root)] = get_backend().reorganize(model=model)
        except Exception as exc:  # noqa: BLE001 - one project must not stop the rest
            logger.warning("memory reorganize of a project failed: %s", exc)
            reports[str(root)] = {"status": "failed", "error": str(exc)}
    return reports


def organize_due_spaces(*, model=None) -> dict:
    """Organize every memory whose writes have reached the thresholds.

    The idle watcher calls this after each pass. A memory that has not
    gathered enough writes costs one state-file read and no model call;
    one that has gets the scoped pass of ``organizing.organize_changed``.
    One memory failing never stops the rest.
    """
    from . import is_enabled, project_layer
    from .organizing import organize_if_due

    if not is_enabled():
        return {"status": "disabled"}
    reports: dict = {}

    def run(name, space=None):
        try:
            if space is None:
                reports[name] = organize_if_due(model=model)
            else:
                with space:
                    reports[name] = organize_if_due(model=model)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory organize of %s failed: %s", name, exc)
            reports[name] = {"status": "failed", "error": str(exc)}

    run("personal")
    try:
        spaces = list(_agent_spaces())
    except Exception as exc:  # noqa: BLE001 - the other memories still count
        logger.debug("memory: agent spaces unavailable: %s", exc)
        spaces = []
    for agent_id, space in spaces:
        run(f"agent:{agent_id}", space)
    for root in project_layer.project_roots():
        run(str(root), project_layer.use(root, write=True))
    return reports
