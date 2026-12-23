"""Background reaper sweeping idle LSP and MCP servers, Docker containers, and worktrees.

A local MCP server is stopped only as a process: its tools stay listed and
the next request starts it again (``extensions/mcp/registry.py``).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import sys
import threading
from typing import Any, Callable

from openprogram.host._platform import background_passes

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReapReport:
    lsp_closed: int = 0
    mcp_disconnected: int = 0
    containers_reaped: int = 0
    worktrees_reclaimed: int = 0
    retention_purged: int = 0
    approvals_escalated: int = 0
    mcp_tokens_refreshed: int = 0
    sandboxes_reaped: int = 0
    compaction_requests_dropped: int = 0
    errors: tuple[str, ...] = field(default_factory=tuple)


class IdleResourceReaper:
    """Periodic daemon reaper bounds-capping idle host/container/worktree resources."""

    def __init__(
        self,
        *,
        interval_s: float = 300.0,
        lsp_idle_seconds: float = 900.0,
        mcp_idle_seconds: float | None = 1800.0,
        docker_idle_seconds: float = 1800.0,
        worktree_max_age_seconds: float = 86400.0,
        lsp_reaper: Callable[[float], Any] | None = None,
        mcp_reaper: Callable[[float], Any] | None = None,
        docker_reaper: Callable[..., list[str]] | None = None,
        worktree_reaper: Callable[..., list[str]] | None = None,
        retention_reaper: Callable[[], Any] | None = None,
        approval_escalator: Callable[[], Any] | None = None,
        mcp_token_refresher: Callable[[], Any] | None = None,
        sandbox_reaper: Callable[[], Any] | None = None,
    ) -> None:
        self.interval_s = max(1.0, float(interval_s))
        self.lsp_idle_seconds = max(0.0, float(lsp_idle_seconds))
        #: None: MCP servers keep running.
        self.mcp_idle_seconds = None if mcp_idle_seconds is None else max(0.0, float(mcp_idle_seconds))
        self.docker_idle_seconds = max(0.0, float(docker_idle_seconds))
        self.worktree_max_age_seconds = max(0.0, float(worktree_max_age_seconds))
        self._lsp_reaper = lsp_reaper
        self._mcp_reaper = mcp_reaper
        self._docker_reaper = docker_reaper
        self._worktree_reaper = worktree_reaper
        self._retention_reaper = retention_reaper
        self._approval_escalator = approval_escalator
        self._mcp_token_refresher = mcp_token_refresher
        self._sandbox_reaper = sandbox_reaper
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def run_once(self) -> ReapReport:
        errors: list[str] = []
        lsp_closed = 0
        mcp_disconnected = 0
        containers_reaped = 0
        worktrees_reclaimed = 0

        try:
            lsp_fn = self._lsp_reaper
            if lsp_fn is None:
                from openprogram.host.lsp import shutdown_idle_servers

                lsp_fn = shutdown_idle_servers
            closed = lsp_fn(self.lsp_idle_seconds)
            lsp_closed = len(closed or ())
        except Exception as exc:
            errors.append(f"lsp: {type(exc).__name__}: {exc}")
            _log.debug("idle LSP reap failed", exc_info=True)

        try:
            mcp_fn = self._mcp_reaper
            if mcp_fn is None:
                # Nothing runs before the registry is loaded, and loading it takes the MCP SDK along.
                mcp_registry = sys.modules.get("openprogram.extensions.mcp.registry")
                mcp_fn = getattr(mcp_registry, "stop_idle_servers", None) or (lambda _idle: ())
            res = None if self.mcp_idle_seconds is None else mcp_fn(self.mcp_idle_seconds)
            if asyncio.iscoroutine(res):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    res = asyncio.run(res)
                else:
                    from concurrent.futures import ThreadPoolExecutor

                    pool = ThreadPoolExecutor(max_workers=1)
                    try:
                        res = pool.submit(asyncio.run, res).result(timeout=30.0)
                    finally:
                        pool.shutdown(wait=False, cancel_futures=True)
            mcp_disconnected = len(res or ())
        except Exception as exc:
            errors.append(f"mcp: {type(exc).__name__}: {exc}")
            _log.debug("idle MCP reap failed", exc_info=True)

        try:
            docker_fn = self._docker_reaper
            if docker_fn is None:
                from openprogram.host.backend.docker import (
                    get_docker_warm_pool,
                    reap_idle_containers,
                )

                pool_reaped = get_docker_warm_pool().drain_idle() or []
                reaped = reap_idle_containers(idle_seconds=self.docker_idle_seconds) or []
                containers_reaped = len(pool_reaped) + len(reaped)
            else:
                reaped = docker_fn(idle_seconds=self.docker_idle_seconds)
                containers_reaped = len(reaped or ())
        except Exception as exc:
            errors.append(f"docker: {type(exc).__name__}: {exc}")
            _log.debug("idle Docker reap failed", exc_info=True)

        try:
            wt_fn = self._worktree_reaper
            if wt_fn is None:
                from openprogram.state.worktree.manager import get_manager

                wt_fn = get_manager().gc_abandoned_worktrees
            reclaimed = wt_fn(max_age_seconds=self.worktree_max_age_seconds)
            worktrees_reclaimed = len(reclaimed or ())
        except Exception as exc:
            errors.append(f"worktree: {type(exc).__name__}: {exc}")
            _log.debug("abandoned worktree GC failed", exc_info=True)

        retention_purged = 0
        if self._retention_reaper is not None:
            try:
                res = self._retention_reaper()
                if isinstance(res, int):
                    retention_purged = res
                elif res is not None:
                    retention_purged = len(res)
            except Exception as exc:
                errors.append(f"retention: {type(exc).__name__}: {exc}")
                _log.debug("retention reaper failed", exc_info=True)

        approvals_escalated = 0
        try:
            if self._approval_escalator is not None:
                res = self._approval_escalator()
                if isinstance(res, int):
                    approvals_escalated = res
                elif res is not None:
                    approvals_escalated = len(res)
            else:
                from openprogram.runtime.execution import default_store
                from openprogram.runtime.permissions.approvals import escalation as _escalation
                from openprogram.state.paths import get_state_dir

                if (
                    _escalation._DEFAULT_ROUTER is not None
                    or (get_state_dir() / "run-state" / "approval_escalations.db").exists()
                ):
                    actions = _escalation.get_approval_escalation_router().evaluate_due_escalations(
                        store=default_store(),
                    )
                    approvals_escalated = len(actions or ())
        except Exception as exc:
            errors.append(f"approval_escalation: {type(exc).__name__}: {exc}")
            _log.debug("approval escalation tick failed", exc_info=True)

        mcp_tokens_refreshed = 0
        try:
            if self._mcp_token_refresher is not None:
                res = self._mcp_token_refresher()
                if isinstance(res, dict):
                    mcp_tokens_refreshed = int(res.get("refreshed") or 0)
                elif isinstance(res, int):
                    mcp_tokens_refreshed = res
            else:
                from openprogram.extensions.mcp.config import get_tokens_dir
                from openprogram.extensions.mcp.token_storage import refresh_all_expiring_mcp_tokens

                tdir = get_tokens_dir()
                if tdir.is_dir() and any(tdir.glob("*.json")):
                    res = refresh_all_expiring_mcp_tokens()
                    mcp_tokens_refreshed = int(res.get("refreshed") or 0)
                    errors.extend(str(e) for e in (res.get("errors") or ()))
        except Exception as exc:
            errors.append(f"mcp_token_refresh: {type(exc).__name__}: {exc}")
            _log.debug("proactive MCP token refresh failed", exc_info=True)

        sandboxes_reaped = 0
        try:
            if self._sandbox_reaper is not None:
                res = self._sandbox_reaper()
                if isinstance(res, int):
                    sandboxes_reaped = res
                elif res is not None:
                    sandboxes_reaped = len(res)
            else:
                from openprogram.operations import sandbox_manager as _sandbox_mgr
                from openprogram.state.paths import get_state_dir
                from openprogram.state.relational import configured_relational_dialect

                if (
                    _sandbox_mgr._DEFAULT_MANAGER is not None
                    or (get_state_dir() / "sandboxes" / "sandboxes.sqlite").exists()
                    or configured_relational_dialect() == "postgres"
                ):
                    res = _sandbox_mgr.get_sandbox_manager().reap_expired()
                    if isinstance(res, int):
                        sandboxes_reaped = res
                    elif res is not None:
                        sandboxes_reaped = len(res)
        except Exception as exc:
            errors.append(f"sandboxes: {type(exc).__name__}: {exc}")
            _log.debug("expired sandbox reap failed", exc_info=True)

        compaction_requests_dropped = 0
        try:
            from openprogram.runtime.context.compaction.fork import drop_expired

            compaction_requests_dropped = drop_expired()
        except Exception as exc:
            errors.append(f"compaction_requests: {type(exc).__name__}: {exc}")
            _log.debug("expired compaction requests not dropped", exc_info=True)

        return ReapReport(
            lsp_closed=lsp_closed,
            mcp_disconnected=mcp_disconnected,
            containers_reaped=containers_reaped,
            worktrees_reclaimed=worktrees_reclaimed,
            retention_purged=retention_purged,
            approvals_escalated=approvals_escalated,
            mcp_tokens_refreshed=mcp_tokens_refreshed,
            sandboxes_reaped=sandboxes_reaped,
            compaction_requests_dropped=compaction_requests_dropped,
            errors=tuple(errors),
        )

    def _loop(self) -> None:
        while not background_passes.wait(self._stop, self.interval_s):
            try:
                self.run_once()
            except Exception:
                _log.debug("idle reaper cycle failed", exc_info=True)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            t = threading.Thread(target=self._loop, daemon=True, name="openprogram-idle-reaper")
            t.start()
            self._thread = t

    def stop(self, *, timeout_s: float = 2.0) -> None:
        with self._lock:
            self._stop.set()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_s)))


_REAPER_LOCK = threading.Lock()
_DEFAULT_REAPER: IdleResourceReaper | None = None


def start_idle_reaper(**kwargs: Any) -> IdleResourceReaper:
    """Start and return the process-wide :class:`IdleResourceReaper`."""
    global _DEFAULT_REAPER
    with _REAPER_LOCK:
        if _DEFAULT_REAPER is None:
            _DEFAULT_REAPER = IdleResourceReaper(**kwargs)
        _DEFAULT_REAPER.start()
        return _DEFAULT_REAPER


def stop_idle_reaper(*, timeout_s: float = 2.0) -> None:
    """Stop and clear the process-wide :class:`IdleResourceReaper`."""
    global _DEFAULT_REAPER
    with _REAPER_LOCK:
        reaper = _DEFAULT_REAPER
        _DEFAULT_REAPER = None
    if reaper is not None:
        reaper.stop(timeout_s=timeout_s)


__all__ = [
    "IdleResourceReaper",
    "ReapReport",
    "start_idle_reaper",
    "stop_idle_reaper",
]
