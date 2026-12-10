"""Event-driven local filesystem watcher for sub-second P2P bidirectional workspace sync."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path
import threading
from typing import Any

from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.operations.mesh.workspace_sync import (
    invalidate_merkle_stat_cache,
    is_sync_path_suppressed,
    reconcile_sync_pair_remote,
    should_ignore_watch_rel_path,
)

_log = logging.getLogger(__name__)
_DEFAULT_DEBOUNCE_S = 0.45
_MAX_CONCURRENT_FLUSHES = 4


def _read_debounce_s(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.05, min(10.0, float(explicit)))
    raw = os.environ.get("OPENPROGRAM_MESH_WATCH_DEBOUNCE_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return max(0.05, min(10.0, val))
        except ValueError:
            pass
    return _DEFAULT_DEBOUNCE_S


def _safe_resolve_str(path_val: str | Path) -> str:
    try:
        return str(Path(path_val).resolve())
    except OSError:
        return str(path_val)


def _extract_rel_under_prefix(changed_path: str | Path, prefix: str) -> str:
    res = _safe_resolve_str(changed_path)
    if not res.startswith(prefix):
        return ""
    return res[len(prefix):]


def _make_watch_filter(prefix: str):
    def _watch_filter(_change: Any, path_str: str) -> bool:
        rel = _extract_rel_under_prefix(path_str, prefix)
        if not rel or should_ignore_watch_rel_path(rel):
            return False
        return True

    return _watch_filter


def _collect_active_sync_roots(st: Any) -> dict[str, list[str]]:
    pairs = st.list_sync_pairs()
    mapping: dict[str, list[str]] = {}
    for pair in pairs:
        if str(pair.get("status") or "") in {"paused", "revoked"}:
            continue
        pair_id = str(pair.get("pair_id") or "").strip()
        raw_root = str(pair.get("local_root") or "").strip()
        if not pair_id or not raw_root:
            continue
        try:
            resolved = Path(raw_root).resolve()
            if not resolved.is_dir():
                continue
        except OSError:
            continue
        mapping.setdefault(str(resolved), []).append(pair_id)
    return mapping


class MeshWorkspaceWatcher:
    """Watches paired workspace roots via ``watchfiles.awatch`` and triggers debounced P2P delta syncs."""

    def __init__(self, *, debounce_s: float | None = None) -> None:
        self.debounce_s = _read_debounce_s(debounce_s)
        self._lock = threading.Lock()
        self._coord: MeshCoordinator | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._watch_tasks: dict[str, tuple[str, asyncio.Task[None], asyncio.Event]] = {}
        self._root_to_pairs: dict[str, list[str]] = {}
        self._debounce_timers: dict[str, asyncio.TimerHandle] = {}
        self._flush_tasks: set[asyncio.Task[Any]] = set()
        self._flush_sem: asyncio.Semaphore | None = None
        self._events_seen = 0
        self._events_suppressed = 0
        self._syncs_triggered = 0
        self._sync_errors = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "watched_roots": list(self._watch_tasks.keys()),
                "debounce_s": self.debounce_s,
                "events_seen": self._events_seen,
                "events_suppressed": self._events_suppressed,
                "syncs_triggered": self._syncs_triggered,
                "sync_errors": self._sync_errors,
                "active_timers": len(self._debounce_timers),
            }

    async def refresh_watches(self, coord: MeshCoordinator) -> list[str]:
        """Synchronize running ``watchfiles`` tasks with active non-paused ``mesh_sync_pairs``."""
        loop = asyncio.get_running_loop()
        st = coord.store()
        desired = await asyncio.to_thread(_collect_active_sync_roots, st)
        to_stop: list[tuple[asyncio.Task[None], asyncio.Event]] = []
        with self._lock:
            self._coord = coord
            self._loop = loop
            if self._flush_sem is None:
                self._flush_sem = asyncio.Semaphore(_MAX_CONCURRENT_FLUSHES)
            self._root_to_pairs = desired

            for root_str in list(self._watch_tasks.keys()):
                if root_str not in desired:
                    _p, task, stop_ev = self._watch_tasks.pop(root_str)
                    stop_ev.set()
                    to_stop.append((task, stop_ev))
                    timer = self._debounce_timers.pop(root_str, None)
                    if timer is not None:
                        timer.cancel()

            for root_str in desired:
                existing = self._watch_tasks.get(root_str)
                if existing is None or existing[1].done():
                    stop_ev = asyncio.Event()
                    task = loop.create_task(
                        self._watch_root(root_str, stop_ev),
                        name=f"mesh-ws-watch:{Path(root_str).name}",
                    )
                    self._watch_tasks[root_str] = (root_str, task, stop_ev)

        for task, _ev in to_stop:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        return sorted(desired.keys())

    async def stop(self) -> None:
        with self._lock:
            watchers = list(self._watch_tasks.values())
            self._watch_tasks.clear()
            timers = list(self._debounce_timers.values())
            self._debounce_timers.clear()
            flushes = list(self._flush_tasks)
            self._flush_tasks.clear()
            self._root_to_pairs.clear()
            self._loop = None
            self._coord = None
            self._flush_sem = None
        for t in timers:
            t.cancel()
        for _root, task, stop_ev in watchers:
            stop_ev.set()
            if not task.done():
                task.cancel()
        for _root, task, _ev in watchers:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for ft in flushes:
            if not ft.done():
                ft.cancel()
        if flushes:
            await asyncio.gather(*flushes, return_exceptions=True)

    def trigger_path(self, file_path: str) -> bool:
        """Fast-path notification when a tool edits/writes *file_path*; invalidates cache and schedules push."""
        clean = str(file_path or "").strip()
        if not clean:
            return False
        invalidate_merkle_stat_cache(clean)
        try:
            resolved_str = str(Path(clean).resolve())
        except OSError:
            resolved_str = clean

        matched_root: str | None = None
        with self._lock:
            loop = self._loop
            for root_str in self._root_to_pairs:
                prefix = root_str.rstrip("/") + "/"
                if resolved_str == root_str or resolved_str.startswith(prefix):
                    rel = resolved_str[len(prefix):] if resolved_str.startswith(prefix) else ""
                    if rel and (
                        should_ignore_watch_rel_path(rel)
                        or is_sync_path_suppressed(Path(root_str), rel)
                    ):
                        self._events_suppressed += 1
                        return False
                    matched_root = root_str
                    break
        if matched_root is None or loop is None or loop.is_closed():
            return False

        def _sched() -> None:
            self._schedule_debounce(matched_root)

        try:
            cur_loop = asyncio.get_running_loop()
        except RuntimeError:
            cur_loop = None
        try:
            if cur_loop is loop:
                _sched()
            else:
                loop.call_soon_threadsafe(_sched)
            return True
        except RuntimeError:
            return False

    def _schedule_debounce(self, root_str: str) -> None:
        with self._lock:
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            self._events_seen += 1
            prev = self._debounce_timers.pop(root_str, None)
            if prev is not None:
                prev.cancel()
            handle = loop.call_later(self.debounce_s, lambda r=root_str: self._enqueue_flush(r))
            self._debounce_timers[root_str] = handle

    def _enqueue_flush(self, root_str: str) -> None:
        with self._lock:
            self._debounce_timers.pop(root_str, None)
            loop = self._loop
        if loop is None or loop.is_closed():
            return
        task = loop.create_task(self._flush_root(root_str), name=f"mesh-ws-flush:{Path(root_str).name}")
        with self._lock:
            self._flush_tasks.add(task)
        task.add_done_callback(self._discard_flush_task)

    def _discard_flush_task(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._flush_tasks.discard(task)

    async def _flush_root(self, root_str: str) -> None:
        with self._lock:
            coord = self._coord
            pair_ids = list(self._root_to_pairs.get(root_str) or ())
            sem = self._flush_sem
        if coord is None or not pair_ids:
            return
        for pair_id in pair_ids:
            try:
                if sem is not None:
                    async with sem:
                        await asyncio.wait_for(reconcile_sync_pair_remote(coord, pair_id), timeout=15.0)
                else:
                    await asyncio.wait_for(reconcile_sync_pair_remote(coord, pair_id), timeout=15.0)
                with self._lock:
                    self._syncs_triggered += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                with self._lock:
                    self._sync_errors += 1
                _log.debug("debounced workspace sync failed for %s (%s)", root_str, pair_id, exc_info=True)

    async def _watch_root(self, root_str: str, stop_ev: asyncio.Event) -> None:
        from watchfiles import awatch

        root = Path(root_str)
        prefix = root_str.rstrip("/") + "/"
        watch_filter = _make_watch_filter(prefix)

        try:
            async for changes in awatch(
                root,
                watch_filter=watch_filter,
                stop_event=stop_ev,
                debounce=int(max(100, min(2000, self.debounce_s * 1000.0))),
                step=100,
                recursive=True,
            ):
                if stop_ev.is_set():
                    break
                dirty = False
                for _chg_type, changed_path in changes:
                    invalidate_merkle_stat_cache(changed_path)
                    rel = _extract_rel_under_prefix(changed_path, prefix)
                    if not rel or should_ignore_watch_rel_path(rel):
                        continue
                    if is_sync_path_suppressed(root, rel):
                        with self._lock:
                            self._events_suppressed += 1
                        continue
                    dirty = True
                if dirty:
                    self._schedule_debounce(root_str)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug("workspace awatch exited for %s", root_str, exc_info=True)


_WATCHER_LOCK = threading.Lock()
_DEFAULT_WATCHER: MeshWorkspaceWatcher | None = None


def get_mesh_workspace_watcher() -> MeshWorkspaceWatcher:
    global _DEFAULT_WATCHER
    with _WATCHER_LOCK:
        if _DEFAULT_WATCHER is None:
            _DEFAULT_WATCHER = MeshWorkspaceWatcher()
        return _DEFAULT_WATCHER


async def stop_mesh_workspace_watcher() -> None:
    global _DEFAULT_WATCHER
    with _WATCHER_LOCK:
        w = _DEFAULT_WATCHER
        _DEFAULT_WATCHER = None
    if w is not None:
        await w.stop()


__all__ = [
    "MeshWorkspaceWatcher",
    "get_mesh_workspace_watcher",
    "stop_mesh_workspace_watcher",
]
