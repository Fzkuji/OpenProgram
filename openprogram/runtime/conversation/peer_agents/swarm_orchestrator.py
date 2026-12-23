"""Distributed multi-agent swarm orchestration with DAG dependencies, budget caps & merge trains."""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import asdict, dataclass, field
import fnmatch
import heapq
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Awaitable, Callable, Literal, Sequence
import uuid

from openprogram.state import work
from openprogram.state.backend_adapter import get_state_backend_adapter
from openprogram.state.store.project.work_board import (
    ProjectWorkBoard,
    validate_project_id,
    work_board_for_project,
)

from .team_coordinator import TeamCoordinator

_log = logging.getLogger(__name__)
_SWARM_KV_NS = "swarm_runs"


@dataclass(frozen=True)
class SwarmTaskSpec:
    """Declarative unit of work in a distributed swarm DAG."""

    task_id: str
    title: str
    prompt: str
    role: str = "worker"
    required_skills: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    priority: int = 0
    worktree_branch: str | None = None
    max_budget_usd: float | None = None
    placement: dict[str, Any] | None = None
    write_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class SwarmTaskOutcome:
    """Outcome returned by a swarm task executor."""

    task_id: str
    status: Literal["completed", "failed", "cancelled"]
    output: Any = None
    error: str | None = None
    cost_usd: float = 0.0
    tokens_used: int = 0
    worker_id: str = ""
    worktree_branch: str | None = None


@dataclass(frozen=True)
class SwarmRunRecord:
    """Durable state snapshot for a distributed multi-agent swarm run."""

    swarm_id: str
    project_id: str
    workspace_id: str
    org_id: str | None
    session_id: str | None
    status: Literal["queued", "running", "completed", "failed", "cancelled", "budget_exceeded"]
    max_concurrency: int
    total_budget_usd: float | None
    spent_usd: float
    total_tokens: int
    auto_merge: bool
    source_repo: str | None
    base_ref: str
    integration_branch: str | None
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    merge_result: dict[str, Any] | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    authority: dict[str, Any] | None = None


def _topo_order(tasks: Sequence[SwarmTaskSpec]) -> list[SwarmTaskSpec]:
    if not tasks:
        raise ValueError("swarm requires at least one task")
    by_id: dict[str, SwarmTaskSpec] = {}
    for t in tasks:
        tid = str(t.task_id or "").strip()
        if not tid:
            raise ValueError("swarm task_id must be non-empty")
        if tid in by_id:
            raise ValueError(f"duplicate swarm task_id: {tid!r}")
        by_id[tid] = t
    for t in tasks:
        for dep in t.depends_on:
            if dep not in by_id:
                raise ValueError(f"task {t.task_id!r} depends on unknown task {dep!r}")

    indeg: dict[str, int] = {t.task_id: len(set(t.depends_on)) for t in tasks}
    children: dict[str, list[str]] = {t.task_id: [] for t in tasks}
    for t in tasks:
        for dep in set(t.depends_on):
            children[dep].append(t.task_id)

    ready = [tid for tid, deg in indeg.items() if deg == 0]
    ordered: list[SwarmTaskSpec] = []
    while ready:
        cur = ready.pop(0)
        ordered.append(by_id[cur])
        for ch in children[cur]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                ready.append(ch)
    if len(ordered) != len(tasks):
        raise ValueError("swarm task dependencies contain a cycle")
    return ordered


_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "cancelled"})
_GLOB_META_RE = re.compile(r"[*?\[\]]")


def _normalize_write_path(raw: str) -> str:
    raw_str = str(raw or "")
    if any(ch in raw_str for ch in ("\x00", "\r", "\n")):
        raise ValueError("invalid control character in swarm write_paths")
    clean = raw_str.strip().replace("\\", "/")
    if clean.startswith("/") or (len(clean) >= 2 and clean[0].isalpha() and clean[1] == ":"):
        raise ValueError("absolute path not allowed in swarm write_paths")
    while clean.startswith("./"):
        clean = clean[2:]
    clean = clean.strip("/")
    if not clean or clean in {".", "*"}:
        return "*"
    parts = [p for p in clean.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("path traversal not allowed in swarm write_paths")
    return "/".join(parts) or "*"


def _has_glob(text: str) -> bool:
    return bool(_GLOB_META_RE.search(text))


def _segment_glob_overlap(sa: str, sb: str) -> bool:
    if sa == sb or sa == "*" or sb == "*":
        return True
    ga, gb = _has_glob(sa), _has_glob(sb)
    if not ga and not gb:
        return sa == sb
    if not ga:
        return fnmatch.fnmatchcase(sa, sb)
    if not gb:
        return fnmatch.fnmatchcase(sb, sa)
    if fnmatch.fnmatchcase(sa, sb) or fnmatch.fnmatchcase(sb, sa):
        return True
    # Two wildcard segments: reject only if fixed non-glob prefixes or suffixes conflict.
    pa = _GLOB_META_RE.split(sa, maxsplit=1)[0]
    pb = _GLOB_META_RE.split(sb, maxsplit=1)[0]
    min_p = min(len(pa), len(pb))
    if min_p and pa[:min_p] != pb[:min_p]:
        return False
    def _literal_suffix(seg: str) -> str:
        last = -1
        for ch in ("*", "?", "]", "["):
            idx = seg.rfind(ch)
            if idx > last:
                last = idx
        return seg[last + 1 :]
    xa = _literal_suffix(sa)
    xb = _literal_suffix(sb)
    min_s = min(len(xa), len(xb))
    if min_s and xa[-min_s:] != xb[-min_s:]:
        return False
    return True


def _segments_overlap(segs_a: tuple[str, ...], segs_b: tuple[str, ...]) -> bool:
    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        na, nb = len(segs_a), len(segs_b)
        if i == na and j == nb:
            return True
        # Exact path prefix (e.g. directory 'src' overlaps 'src/foo.py' or 'src/*.py')
        if i == na:
            res = not _has_glob(segs_a[-1]) if na > 0 else True
            if not res and segs_a[-1] in {"*", "**"}:
                res = True
            memo[key] = res
            return res
        if j == nb:
            res = not _has_glob(segs_b[-1]) if nb > 0 else True
            if not res and segs_b[-1] in {"*", "**"}:
                res = True
            memo[key] = res
            return res
        sa, sb = segs_a[i], segs_b[j]
        res = False
        if sa == "**":
            res = _dp(i + 1, j) or _dp(i, j + 1) or _dp(i + 1, j + 1)
        elif sb == "**":
            res = _dp(i, j + 1) or _dp(i + 1, j) or _dp(i + 1, j + 1)
        elif _segment_glob_overlap(sa, sb):
            res = _dp(i + 1, j + 1)
        memo[key] = res
        return res

    return _dp(0, 0)


def _single_path_overlaps(pa: str, pb: str) -> bool:
    if pa == "*" or pb == "*" or pa == pb:
        return True
    if not _has_glob(pa) and not _has_glob(pb):
        return pa.startswith(pb + "/") or pb.startswith(pa + "/")
    if _segments_overlap(tuple(pa.split("/")), tuple(pb.split("/"))):
        return True
    if _has_glob(pa) and fnmatch.fnmatchcase(pb, pa):
        return True
    if _has_glob(pb) and fnmatch.fnmatchcase(pa, pb):
        return True
    return False


def _write_paths_overlap(paths_a: Sequence[str], paths_b: Sequence[str]) -> bool:
    for pa in paths_a:
        for pb in paths_b:
            if _single_path_overlaps(pa, pb):
                return True
    return False


def _apply_write_path_conflict_edges(
    tasks: Sequence[SwarmTaskSpec],
) -> tuple[list[SwarmTaskSpec], dict[str, list[str]]]:
    """Serialize overlapping ``write_paths`` via synthetic ordering edges without mutating logical ``depends_on``."""
    _topo_order(tasks)
    by_id = {t.task_id: t for t in tasks}
    indeg: dict[str, int] = {t.task_id: len(set(t.depends_on)) for t in tasks}
    children: dict[str, list[str]] = {t.task_id: [] for t in tasks}
    for t in tasks:
        for dep in set(t.depends_on):
            children[dep].append(t.task_id)

    heap: list[tuple[int, str]] = [(-int(by_id[tid].priority), tid) for tid, d in indeg.items() if d == 0]
    heapq.heapify(heap)
    prio_order: list[SwarmTaskSpec] = []
    while heap:
        _neg_p, tid = heapq.heappop(heap)
        prio_order.append(by_id[tid])
        for ch in children[tid]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                heapq.heappush(heap, (-int(by_id[ch].priority), ch))

    norm_paths: dict[str, tuple[str, ...]] = {}
    for t in prio_order:
        cleaned_list: list[str] = []
        for raw_p in t.write_paths:
            raw_str = str(raw_p or "")
            if any(ch in raw_str for ch in ("\x00", "\r", "\n")):
                raise ValueError("invalid control character in swarm write_paths")
            if not raw_str.strip():
                continue
            cleaned_list.append(_normalize_write_path(raw_str))
        norm_paths[t.task_id] = tuple(cleaned_list)

    ancestors: dict[str, set[str]] = {}
    processed: list[str] = []
    synthetic_map: dict[str, list[str]] = {}
    augmented: list[SwarmTaskSpec] = []

    for t in prio_order:
        tid = t.task_id
        anc: set[str] = set()
        for d in t.depends_on:
            anc.add(d)
            anc.update(ancestors[d])
        syn_deps: list[str] = []
        t_paths = norm_paths[tid]
        if t_paths:
            for prev_tid in reversed(processed):
                if prev_tid in anc:
                    continue
                if _write_paths_overlap(t_paths, norm_paths[prev_tid]):
                    syn_deps.append(prev_tid)
                    anc.add(prev_tid)
                    anc.update(ancestors[prev_tid])
        ancestors[tid] = anc
        processed.append(tid)
        synthetic_map[tid] = list(reversed(syn_deps))
        if t_paths != t.write_paths:
            augmented.append(
                SwarmTaskSpec(
                    task_id=t.task_id,
                    title=t.title,
                    prompt=t.prompt,
                    role=t.role,
                    required_skills=t.required_skills,
                    depends_on=t.depends_on,
                    priority=t.priority,
                    worktree_branch=t.worktree_branch,
                    max_budget_usd=t.max_budget_usd,
                    placement=t.placement,
                    write_paths=t_paths,
                )
            )
        else:
            augmented.append(t)

    return _topo_order(augmented), synthetic_map


def _emit_swarm_event(
    event_type: str,
    rec: SwarmRunRecord,
    *,
    adapter: Any = None,
    **extra: Any,
) -> None:
    try:
        from openprogram.runtime.events import emit_ws_frame
        from openprogram.runtime.events.bus import emit_safe
        from openprogram.state.live_events import get_live_event_bus, swarm_channel

        payload = {
            "type": event_type,
            "swarm_id": rec.swarm_id,
            "project_id": rec.project_id,
            "workspace_id": rec.workspace_id,
            "session_id": rec.session_id,
            "status": rec.status,
            "spent_usd": rec.spent_usd,
            "total_tokens": rec.total_tokens,
            **extra,
        }
        emit_ws_frame(payload)
        emit_safe(event_type, "swarm", payload)
        get_live_event_bus().publish(
            swarm_channel(rec.workspace_id, rec.swarm_id),
            event_type,
            payload,
            workspace_id=rec.workspace_id,
            adapter=adapter,
        )
    except Exception:
        _log.debug("swarm WS event emit failed (%s)", event_type, exc_info=True)


class DistributedSwarmOrchestrator:
    """Orchestrates parallel DAG agent swarms via ``DistributedQueueAdapter`` & ``ProjectWorkBoard``."""

    def __init__(
        self,
        *,
        adapter: Any = None,
        state_dir: Path | str | None = None,
        clock=time.time,
        placement_resolver: Callable[[SwarmTaskSpec, dict[str, Any]], Any] | None = None,
        placement_releaser: Callable[[str], Any] | None = None,
    ) -> None:
        self._adapter = adapter
        self._state_dir = state_dir
        self._clock = clock
        self._placement_resolver = placement_resolver
        self._placement_releaser = placement_releaser
        self._lock = threading.RLock()

    def _backend(self) -> Any:
        return self._adapter if self._adapter is not None else get_state_backend_adapter()

    def _board(self, project_id: str, *, workspace_id: str = "default") -> ProjectWorkBoard:
        ws = validate_project_id(workspace_id)
        pid = validate_project_id(project_id)
        scoped = validate_project_id(f"{ws}__{pid}")
        return work_board_for_project(scoped, state_dir=self._state_dir)

    @contextlib.contextmanager
    def _swarm_dist_lock(self, backend: Any, swarm_id: str):
        acquire = getattr(backend, "acquire", None)
        release = getattr(backend, "release", None)
        if not callable(acquire) or not callable(release):
            yield
            return
        owner = f"swarm:{os.getpid()}:{threading.get_ident()}:{uuid.uuid4().hex[:6]}"
        key = f"swarm-state:{swarm_id}"
        acquired = bool(acquire(key, owner=owner, ttl_s=15.0))
        try:
            yield
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    release(key, owner=owner)

    def _queue_name(self, swarm_id: str) -> str:
        return f"swarm:{swarm_id}"

    @staticmethod
    def _encode(rec: SwarmRunRecord) -> bytes:
        return json.dumps(asdict(rec), ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")

    @staticmethod
    def _decode(raw: bytes | None) -> SwarmRunRecord | None:
        if raw is None:
            return None
        try:
            d = json.loads(raw.decode("utf-8"))
        except (TypeError, ValueError):
            return None
        if not isinstance(d, dict):
            return None
        return SwarmRunRecord(
            swarm_id=str(d.get("swarm_id") or ""),
            project_id=str(d.get("project_id") or "default"),
            workspace_id=str(d.get("workspace_id") or "default"),
            org_id=d.get("org_id"),
            session_id=d.get("session_id"),
            status=d.get("status", "queued"),
            max_concurrency=max(1, int(d.get("max_concurrency") or 4)),
            total_budget_usd=float(d["total_budget_usd"]) if d.get("total_budget_usd") is not None else None,
            spent_usd=float(d.get("spent_usd") or 0.0),
            total_tokens=int(d.get("total_tokens") or 0),
            auto_merge=bool(d.get("auto_merge", False)),
            source_repo=d.get("source_repo"),
            base_ref=str(d.get("base_ref") or "HEAD"),
            integration_branch=d.get("integration_branch"),
            tasks=dict(d.get("tasks") or {}),
            merge_result=d.get("merge_result"),
            created_at=float(d.get("created_at") or 0.0),
            updated_at=float(d.get("updated_at") or 0.0),
            authority=d.get("authority") if isinstance(d.get("authority"), dict) else None,
        )

    def _save(self, rec: SwarmRunRecord) -> None:
        self._backend().set(_SWARM_KV_NS, rec.swarm_id, self._encode(rec))

    def get_swarm(self, swarm_id: str) -> SwarmRunRecord | None:
        return self._decode(self._backend().get(_SWARM_KV_NS, str(swarm_id)))

    def list_swarms(self, *, workspace_id: str | None = None) -> list[SwarmRunRecord]:
        backend = self._backend()
        out: list[SwarmRunRecord] = []
        for sid in backend.list_prefix(_SWARM_KV_NS, ""):
            rec = self._decode(backend.get(_SWARM_KV_NS, sid))
            if rec is None:
                continue
            if workspace_id is not None and rec.workspace_id != workspace_id:
                continue
            out.append(rec)
        return sorted(out, key=lambda r: r.created_at, reverse=True)

    def create_swarm(
        self,
        *,
        project_id: str = "default",
        workspace_id: str = "default",
        org_id: str | None = None,
        session_id: str | None = None,
        tasks: Sequence[SwarmTaskSpec],
        max_concurrency: int = 4,
        total_budget_usd: float | None = None,
        auto_merge: bool = False,
        source_repo: str | None = None,
        base_ref: str = "HEAD",
        integration_branch: str | None = None,
        swarm_id: str | None = None,
        authority: dict[str, Any] | None = None,
    ) -> SwarmRunRecord:
        from openprogram.state.authority import sanitize_authority_snapshot

        ordered, synthetic_map = _apply_write_path_conflict_edges(tasks)
        pid = validate_project_id(project_id)
        sid = str(swarm_id or f"swm_{uuid.uuid4().hex[:12]}").strip()
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1 or max_concurrency > 64:
            raise ValueError("max_concurrency must be an integer between 1 and 64")
        if total_budget_usd is not None:
            if isinstance(total_budget_usd, bool) or not isinstance(total_budget_usd, (int, float)):
                raise ValueError("total_budget_usd must be numeric")
            if not math.isfinite(float(total_budget_usd)) or float(total_budget_usd) < 0.0:
                raise ValueError("total_budget_usd must be finite and non-negative")
        now = float(self._clock())
        clean_ws = validate_project_id(workspace_id)
        board = self._board(pid, workspace_id=clean_ws)
        backend = self._backend()
        qname = self._queue_name(sid)

        task_states: dict[str, dict[str, Any]] = {}
        for t in ordered:
            wi_id = f"{sid}:{t.task_id}"
            syn_deps = list(synthetic_map.get(t.task_id, ()))
            all_deps = list(dict.fromkeys([*t.depends_on, *syn_deps]))
            board_deps = [f"{sid}:{d}" for d in all_deps]
            board.create_item(
                t.title,
                description=t.prompt,
                priority=t.priority,
                required_skills=t.required_skills,
                metadata={
                    "swarm_id": sid,
                    "task_id": t.task_id,
                    "role": t.role,
                    "worktree_branch": t.worktree_branch,
                    "write_paths": list(t.write_paths),
                },
                item_id=wi_id,
                depends_on=board_deps,
            )
            task_states[t.task_id] = {
                "task_id": t.task_id,
                "title": t.title,
                "prompt": t.prompt,
                "role": t.role,
                "required_skills": list(t.required_skills),
                "depends_on": list(t.depends_on),
                "synthetic_depends_on": syn_deps,
                "write_paths": list(t.write_paths),
                "priority": int(t.priority),
                "worktree_branch": t.worktree_branch,
                "max_budget_usd": t.max_budget_usd,
                "placement": dict(t.placement) if isinstance(t.placement, dict) else None,
                "placement_node_id": None,
                "lease_id": None,
                "status": "queued" if not all_deps else "pending",
                "output": None,
                "error": None,
                "cost_usd": 0.0,
                "tokens_used": 0,
                "worker_id": None,
                "enqueued": not bool(all_deps),
            }

        for t in ordered:
            if not t.depends_on and not synthetic_map.get(t.task_id):
                payload = json.dumps({"swarm_id": sid, "task_id": t.task_id}, separators=(",", ":")).encode("utf-8")
                backend.enqueue(qname, payload, priority=t.priority, dedupe_key=f"{sid}:{t.task_id}")

        rec = SwarmRunRecord(
            swarm_id=sid,
            project_id=pid,
            workspace_id=str(workspace_id or "default"),
            org_id=org_id,
            session_id=session_id,
            status="queued",
            max_concurrency=max(1, int(max_concurrency)),
            total_budget_usd=float(total_budget_usd) if total_budget_usd is not None else None,
            spent_usd=0.0,
            total_tokens=0,
            auto_merge=bool(auto_merge),
            source_repo=source_repo,
            base_ref=str(base_ref or "HEAD"),
            integration_branch=integration_branch,
            tasks=task_states,
            merge_result=None,
            created_at=now,
            updated_at=now,
            authority=sanitize_authority_snapshot(
                authority,
                workspace_id=clean_ws,
                org_id=org_id,
            ),
        )
        with self._lock:
            self._save(rec)
        work.added(work.SWARMS)
        _emit_swarm_event("swarm.created", rec, adapter=self._adapter)
        return rec

    def cancel_swarm(self, swarm_id: str) -> SwarmRunRecord | None:
        with self._lock:
            cur = self.get_swarm(swarm_id)
            if cur is None:
                return None
            if cur.status in {"completed", "failed", "cancelled", "budget_exceeded"}:
                return cur
            now = float(self._clock())
            tasks = {tid: dict(td) for tid, td in cur.tasks.items()}
            board = self._board(cur.project_id, workspace_id=cur.workspace_id)
            for tid, td in tasks.items():
                if td["status"] in {"pending", "queued", "running"}:
                    td["status"] = "cancelled"
                    try:
                        wi = board.get_item(f"{swarm_id}:{tid}")
                        if wi is not None and wi.status not in {"done", "cancelled"}:
                            board.transition(wi.item_id, "cancelled", note="swarm cancelled")
                    except Exception:
                        _log.debug("work board cancel skipped for %s:%s", swarm_id, tid, exc_info=True)
            updated = SwarmRunRecord(
                **{
                    **asdict(cur),
                    "status": "cancelled",
                    "tasks": tasks,
                    "updated_at": now,
                }
            )
            self._save(updated)
        _emit_swarm_event("swarm.cancelled", updated, adapter=self._adapter)
        return updated

    @staticmethod
    def _task_spec_from_dict(td: dict[str, Any]) -> SwarmTaskSpec:
        return SwarmTaskSpec(
            task_id=str(td["task_id"]),
            title=str(td["title"]),
            prompt=str(td["prompt"]),
            role=str(td.get("role") or "worker"),
            required_skills=tuple(td.get("required_skills") or ()),
            depends_on=tuple(td.get("depends_on") or ()),
            priority=int(td.get("priority") or 0),
            worktree_branch=td.get("worktree_branch"),
            max_budget_usd=float(td["max_budget_usd"]) if td.get("max_budget_usd") is not None else None,
            placement=dict(td["placement"]) if isinstance(td.get("placement"), dict) else None,
            write_paths=tuple(td.get("write_paths") or ()),
        )

    def _cancel_dependents_locked(
        self,
        swarm_id: str,
        tasks: dict[str, dict[str, Any]],
        board: ProjectWorkBoard,
        reason: str,
    ) -> None:
        changed = True
        while changed:
            changed = False
            for tid, td in tasks.items():
                if td["status"] != "pending":
                    continue
                if any(tasks[dep]["status"] in {"failed", "cancelled"} for dep in td["depends_on"]):
                    td["status"] = "cancelled"
                    td["error"] = reason
                    changed = True
                    try:
                        wi = board.get_item(f"{swarm_id}:{tid}")
                        if wi is not None and wi.status not in {"done", "cancelled"}:
                            board.transition(wi.item_id, "cancelled", note=reason)
                    except Exception:
                        _log.debug("board cascade cancel skipped for %s:%s", swarm_id, tid, exc_info=True)

    async def run_swarm(
        self,
        swarm_id: str,
        *,
        executor: Callable[[SwarmTaskSpec, dict[str, Any]], Awaitable[SwarmTaskOutcome] | SwarmTaskOutcome],
        consumer: str | None = None,
        visibility_timeout_s: float = 120.0,
        gate_runner: Any = None,
        placement_resolver: Callable[[SwarmTaskSpec, dict[str, Any]], Any] | None = None,
        placement_releaser: Callable[[str], Any] | None = None,
    ) -> SwarmRunRecord:
        initial = self.get_swarm(swarm_id)
        if initial is None:
            raise KeyError(f"unknown swarm: {swarm_id}")
        if initial.status in {"completed", "failed", "cancelled", "budget_exceeded"}:
            return initial

        with self._lock:
            cur = self.get_swarm(swarm_id)
            assert cur is not None
            running = SwarmRunRecord(**{**asdict(cur), "status": "running", "updated_at": float(self._clock())})
            self._save(running)

        backend = self._backend()
        qname = self._queue_name(swarm_id)
        board = self._board(running.project_id, workspace_id=running.workspace_id)
        base_consumer = str(consumer or f"swarm-exec-{uuid.uuid4().hex[:6]}")
        wake_state: dict[str, Any] = {"gen": 0, "evt": asyncio.Event()}

        def _notify_wake() -> None:
            wake_state["gen"] += 1
            wake_state["evt"].set()

        def _is_terminal(tasks: dict[str, dict[str, Any]], status: str) -> bool:
            if status in {"cancelled", "budget_exceeded"}:
                return True
            return all(td["status"] in {"completed", "failed", "cancelled"} for td in tasks.values())

        # Tasks running in this call, by lease attempt: a lease can lapse while
        # the event loop is held up, and the task must not start beside itself.
        executing: dict[str, int] = {}

        async def _keep_lease(job_id: str, worker_id: str) -> None:
            """Extend a job's lease while its task runs, however long that is.

            A refused extension does not end this: a busy queue refuses one too,
            and only the owner's extensions ever succeed."""
            refused = False
            while True:
                await asyncio.sleep(max(0.03, visibility_timeout_s / 3))
                try:
                    extended = await asyncio.to_thread(
                        backend.extend_lease, qname, job_id,
                        consumer=worker_id, visibility_timeout_s=visibility_timeout_s,
                    )
                    if not extended and not refused:
                        _log.warning("swarm %s: the lease of job %s was not extended for %s",
                                     swarm_id, job_id, worker_id)
                    refused = not extended
                except Exception:  # noqa: BLE001 - the next extension may work
                    _log.warning("swarm %s: lease of job %s not extended", swarm_id, job_id, exc_info=True)

        async def _worker(worker_idx: int) -> None:
            """One worker loop; it holds no lease and runs no task once it has ended."""
            held: dict[str, asyncio.Task[None]] = {}
            try:
                await _worker_loop(worker_idx, held)
            finally:
                for task_id, heartbeat in held.items():
                    heartbeat.cancel()
                    executing.pop(task_id, None)

        async def _worker_loop(worker_idx: int, held: dict[str, asyncio.Task[None]]) -> None:
            worker_id = f"{base_consumer}:{worker_idx}"
            while True:
                snap = self.get_swarm(swarm_id)
                if snap is None or _is_terminal(snap.tasks, snap.status):
                    _notify_wake()
                    return
                seen_gen = wake_state["gen"]
                job = await asyncio.to_thread(
                    backend.lease_next,
                    qname,
                    consumer=worker_id,
                    visibility_timeout_s=visibility_timeout_s,
                )
                if job is None:
                    if not any(td["status"] in {"queued", "running"} for td in snap.tasks.values()):
                        return
                    if wake_state["gen"] == seen_gen:
                        wake_state["evt"].clear()
                        try:
                            await asyncio.wait_for(wake_state["evt"].wait(), timeout=0.05)
                        except TimeoutError:
                            pass
                    continue

                try:
                    info = json.loads(job.payload.decode("utf-8"))
                    tid = str(info.get("task_id") or "")
                except Exception:
                    await asyncio.to_thread(backend.ack, qname, job.job_id, consumer=worker_id)
                    continue
                if tid in executing:
                    held_rec = self.get_swarm(swarm_id)
                    if held_rec is None or held_rec.tasks[tid].get("lease_attempt") == executing[tid]:
                        # The run here still counts; only this delivery is used up.
                        await asyncio.to_thread(backend.ack, qname, job.job_id, consumer=worker_id)
                    else:
                        # Taken over elsewhere and lost there too: free again
                        # once the superseded run here has had time to end.
                        await asyncio.to_thread(
                            backend.nack, qname, job.job_id, consumer=worker_id, delay_s=visibility_timeout_s)
                    continue

                dep_outputs: dict[str, Any] = {}
                spec: SwarmTaskSpec | None = None
                budget_tripped = False
                cancelled_now = False
                with self._lock, self._swarm_dist_lock(backend, swarm_id):
                    cur = self.get_swarm(swarm_id)
                    if cur is None or cur.status == "cancelled":
                        cancelled_now = True
                    elif cur.total_budget_usd is not None and cur.spent_usd >= cur.total_budget_usd:
                        budget_tripped = True
                        tasks = {k: dict(v) for k, v in cur.tasks.items()}
                        for k, v in tasks.items():
                            if v["status"] in {"pending", "queued"}:
                                v["status"] = "cancelled"
                                v["error"] = "swarm budget exceeded"
                        tripped_rec = SwarmRunRecord(
                            **{
                                **asdict(cur),
                                "status": "budget_exceeded",
                                "tasks": tasks,
                                "updated_at": float(self._clock()),
                            }
                        )
                        self._save(tripped_rec)
                    elif tid in cur.tasks and cur.tasks[tid]["status"] in {"queued", "running"}:
                        tasks = {k: dict(v) for k, v in cur.tasks.items()}
                        td = tasks[tid]
                        td["status"] = "running"
                        td["worker_id"] = worker_id
                        td["lease_attempt"] = job.attempts
                        for dep in td["depends_on"]:
                            dep_outputs[dep] = tasks[dep].get("output")
                        spec = self._task_spec_from_dict(td)
                        self._save(
                            SwarmRunRecord(**{**asdict(cur), "tasks": tasks, "updated_at": float(self._clock())})
                        )

                if cancelled_now or budget_tripped or spec is None:
                    await asyncio.to_thread(backend.ack, qname, job.job_id, consumer=worker_id)
                    _notify_wake()
                    if cancelled_now or budget_tripped:
                        return
                    continue

                executing[tid] = job.attempts
                held[tid] = asyncio.create_task(_keep_lease(job.job_id, worker_id))

                def _is_current(rec: SwarmRunRecord, task_id: str = tid, attempt: int = job.attempts) -> bool:
                    """Whether no other worker took the task over after this lease lapsed."""
                    return rec.tasks[task_id].get("lease_attempt") == attempt

                def _is_cancelled(is_current: Callable[[SwarmRunRecord], bool] = _is_current) -> bool:
                    cur_s = self.get_swarm(swarm_id)
                    return (cur_s is None or cur_s.status in {"cancelled", "budget_exceeded"}
                            or not is_current(cur_s))

                eff_resolver = placement_resolver or self._placement_resolver
                eff_releaser = placement_releaser or self._placement_releaser
                placement_doc: dict[str, Any] | None = None
                lease_id_held: str | None = None
                placed_node_id: str | None = None

                task_child_sid = f"{swarm_id}:{spec.task_id}"
                with contextlib.suppress(Exception):
                    if running.session_id:
                        from openprogram.runtime.security.taint import inherit_session_taint

                        inherit_session_taint(
                            running.session_id,
                            task_child_sid,
                            workspace_id=running.workspace_id,
                            org_id=running.org_id,
                        )
                ctx = {
                    "swarm_id": swarm_id,
                    "session_id": task_child_sid,
                    "parent_session_id": running.session_id,
                    "project_id": running.project_id,
                    "workspace_id": running.workspace_id,
                    "org_id": running.org_id,
                    "source_repo": running.source_repo,
                    "base_ref": running.base_ref,
                    "worker_id": worker_id,
                    "dependency_outputs": dep_outputs,
                    "authority": running.authority,
                    "is_cancelled": _is_cancelled,
                    "placement_decision": None,
                    "compute_lease": None,
                }
                _emit_swarm_event(
                    "swarm.task.started",
                    running,
                    adapter=self._adapter,
                    task_id=spec.task_id,
                    worker_id=worker_id,
                    role=spec.role,
                )
                try:
                    if spec.placement is not None and eff_resolver is not None:
                        raw_dec = eff_resolver(spec, ctx)
                        if inspect.isawaitable(raw_dec):
                            raw_dec = await raw_dec
                        if isinstance(raw_dec, dict):
                            placement_doc = raw_dec
                            ctx["placement_decision"] = raw_dec
                            placed_node_id = str(raw_dec.get("node_id") or "").strip() or None
                            lease_doc = raw_dec.get("lease")
                            if isinstance(lease_doc, dict):
                                ctx["compute_lease"] = lease_doc
                                lease_id_held = str(lease_doc.get("lease_id") or "").strip() or None
                    raw_out = executor(spec, ctx)
                    outcome = await raw_out if inspect.isawaitable(raw_out) else raw_out
                except Exception as exc:
                    outcome = SwarmTaskOutcome(
                        task_id=spec.task_id,
                        status="failed",
                        error=f"{type(exc).__name__}: {exc}",
                        worker_id=worker_id,
                    )
                finally:
                    if lease_id_held and eff_releaser is not None:
                        try:
                            rel_res = eff_releaser(lease_id_held)
                            if inspect.isawaitable(rel_res):
                                await rel_res
                        except Exception:
                            _log.debug("compute lease release failed for %s", lease_id_held, exc_info=True)

                if (
                    spec.max_budget_usd is not None
                    and outcome.status == "completed"
                    and float(outcome.cost_usd) > float(spec.max_budget_usd)
                ):
                    outcome = SwarmTaskOutcome(
                        task_id=spec.task_id,
                        status="failed",
                        output=outcome.output,
                        error=f"task budget exceeded ({float(outcome.cost_usd):.4f} > {float(spec.max_budget_usd):.4f})",
                        cost_usd=outcome.cost_usd,
                        tokens_used=outcome.tokens_used,
                        worker_id=outcome.worker_id or worker_id,
                        worktree_branch=outcome.worktree_branch,
                    )

                with self._lock, self._swarm_dist_lock(backend, swarm_id):
                    cur = self.get_swarm(swarm_id)
                    assert cur is not None
                    if not _is_current(cur):
                        # What it cost was spent; the task's result is the later attempt's.
                        _log.warning("swarm %s: result of a superseded attempt of task %s ignored", swarm_id, tid)
                        self._save(SwarmRunRecord(**{
                            **asdict(cur),
                            "spent_usd": round(cur.spent_usd + max(0.0, float(outcome.cost_usd)), 6),
                            "total_tokens": cur.total_tokens + max(0, int(outcome.tokens_used)),
                            "updated_at": float(self._clock()),
                        }))
                        held.pop(tid).cancel()
                        del executing[tid]
                        _notify_wake()
                        continue
                    tasks = {k: dict(v) for k, v in cur.tasks.items()}
                    td = tasks[spec.task_id]
                    td["status"] = outcome.status
                    td["output"] = outcome.output
                    td["error"] = outcome.error
                    td["cost_usd"] = float(outcome.cost_usd)
                    td["tokens_used"] = int(outcome.tokens_used)
                    td["worker_id"] = outcome.worker_id or worker_id
                    if placed_node_id:
                        td["placement_node_id"] = placed_node_id
                    if lease_id_held:
                        td["lease_id"] = lease_id_held
                    if placement_doc is not None and not td.get("output") and outcome.status == "failed":
                        td["placement_decision"] = placement_doc
                    if outcome.worktree_branch:
                        td["worktree_branch"] = outcome.worktree_branch

                    try:
                        wi = board.get_item(f"{swarm_id}:{spec.task_id}")
                        if wi is not None and wi.status not in {"done", "cancelled"}:
                            board.transition(
                                wi.item_id,
                                "done" if outcome.status == "completed" else "cancelled",
                                owner_id=td["worker_id"],
                                output=outcome.output,
                                note=outcome.error or "",
                            )
                    except Exception:
                        _log.debug("board task update skipped for %s:%s", swarm_id, spec.task_id, exc_info=True)

                    new_spent = round(cur.spent_usd + max(0.0, float(outcome.cost_usd)), 6)
                    new_tokens = cur.total_tokens + max(0, int(outcome.tokens_used))
                    next_status = cur.status
                    if cur.total_budget_usd is not None and new_spent >= cur.total_budget_usd:
                        pending_or_queued = any(v["status"] in {"pending", "queued"} for v in tasks.values())
                        if pending_or_queued or new_spent > cur.total_budget_usd:
                            next_status = "budget_exceeded"
                            for v in tasks.values():
                                if v["status"] in {"pending", "queued"}:
                                    v["status"] = "cancelled"
                                    v["error"] = "swarm budget exceeded"
                    else:
                        if outcome.status in {"failed", "cancelled"}:
                            self._cancel_dependents_locked(
                                swarm_id, tasks, board, f"upstream task {spec.task_id} {outcome.status}"
                            )
                        for cand_id, cand_td in tasks.items():
                            if cand_td["status"] != "pending" or cand_td["enqueued"]:
                                continue
                            logical_ok = all(tasks[d]["status"] == "completed" for d in cand_td["depends_on"])
                            syn_ok = all(
                                tasks[d]["status"] in _TERMINAL_TASK_STATUSES
                                for d in (cand_td.get("synthetic_depends_on") or ())
                            )
                            if logical_ok and syn_ok:
                                cand_td["status"] = "queued"
                                cand_td["enqueued"] = True
                                pl = json.dumps(
                                    {"swarm_id": swarm_id, "task_id": cand_id}, separators=(",", ":")
                                ).encode("utf-8")
                                backend.enqueue(
                                    qname,
                                    pl,
                                    priority=int(cand_td.get("priority") or 0),
                                    dedupe_key=f"{swarm_id}:{cand_id}",
                                )

                    updated = SwarmRunRecord(
                        **{
                            **asdict(cur),
                            "status": next_status,
                            "spent_usd": new_spent,
                            "total_tokens": new_tokens,
                            "tasks": tasks,
                            "updated_at": float(self._clock()),
                        }
                    )
                    self._save(updated)
                await asyncio.to_thread(backend.ack, qname, job.job_id, consumer=worker_id)
                held.pop(tid).cancel()
                del executing[tid]
                _notify_wake()
                with contextlib.suppress(Exception):
                    if cur.session_id:
                        from openprogram.runtime.security.taint import propagate_child_taint_to_parent

                        out_raw = outcome.output
                        if isinstance(out_raw, (dict, list)):
                            out_txt = json.dumps(out_raw, ensure_ascii=False)[:32768]
                        else:
                            out_txt = str(out_raw or "")[:32768]
                        if outcome.error:
                            out_txt = f"{out_txt}\n{outcome.error}"[:32768]
                        propagate_child_taint_to_parent(
                            task_child_sid,
                            cur.session_id,
                            output_text=out_txt,
                            source_label=f"swarm:{spec.task_id}",
                            workspace_id=cur.workspace_id,
                            org_id=cur.org_id,
                        )
                if outcome.status == "failed":
                    _emit_swarm_event(
                        "swarm.task.failed",
                        updated,
                        adapter=self._adapter,
                        task_id=spec.task_id,
                        task_status=outcome.status,
                        error=outcome.error,
                    )
                else:
                    _emit_swarm_event(
                        "swarm.task.completed",
                        updated,
                        adapter=self._adapter,
                        task_id=spec.task_id,
                        task_status=outcome.status,
                    )

        workers = [asyncio.create_task(_worker(i)) for i in range(running.max_concurrency)]
        await asyncio.gather(*workers)

        with self._lock, self._swarm_dist_lock(backend, swarm_id):
            final_rec = self.get_swarm(swarm_id)
            assert final_rec is not None
            merge_res = final_rec.merge_result
            if final_rec.status in {"cancelled", "budget_exceeded"}:
                final_status = final_rec.status
            elif any(td["status"] == "failed" for td in final_rec.tasks.values()):
                final_status = "failed"
            else:
                final_status = "completed"

        branches: list[str] = []
        if final_status == "completed" and final_rec.auto_merge and final_rec.source_repo:
            branches = [
                str(td["worktree_branch"])
                for td in final_rec.tasks.values()
                if td["status"] == "completed" and td.get("worktree_branch")
            ]
        if branches:
            coord = TeamCoordinator(swarm_id, board)
            merge_res = await asyncio.to_thread(
                coord.merge_completed_worktrees,
                final_rec.source_repo,
                branches,
                base_ref=final_rec.base_ref,
                integration_branch=final_rec.integration_branch or f"swarm/{swarm_id}",
                gate_runner=gate_runner,
            )
            with contextlib.suppress(Exception):
                if final_rec.session_id and isinstance(merge_res, dict):
                    from openprogram.runtime.security.taint import propagate_child_taint_to_parent

                    propagate_child_taint_to_parent(
                        f"{swarm_id}:merge",
                        final_rec.session_id,
                        output_text=json.dumps(merge_res, ensure_ascii=False)[:32768],
                        source_label="swarm_merge",
                        workspace_id=final_rec.workspace_id,
                        org_id=final_rec.org_id,
                    )

        with self._lock, self._swarm_dist_lock(backend, swarm_id):
            latest_rec = self.get_swarm(swarm_id) or final_rec
            done_rec = SwarmRunRecord(
                **{
                    **asdict(latest_rec),
                    "status": final_status,
                    "merge_result": merge_res,
                    "updated_at": float(self._clock()),
                }
            )
            self._save(done_rec)
        _emit_swarm_event("swarm.completed", done_rec, adapter=self._adapter)
        return done_rec


_SWARM_ORCH_LOCK = threading.Lock()
_SWARM_ORCH: DistributedSwarmOrchestrator | None = None


def get_swarm_orchestrator() -> DistributedSwarmOrchestrator:
    global _SWARM_ORCH
    with _SWARM_ORCH_LOCK:
        if _SWARM_ORCH is None:
            _SWARM_ORCH = DistributedSwarmOrchestrator()
        return _SWARM_ORCH


def reset_swarm_orchestrator() -> None:
    global _SWARM_ORCH
    with _SWARM_ORCH_LOCK:
        _SWARM_ORCH = None


__all__ = [
    "DistributedSwarmOrchestrator",
    "SwarmRunRecord",
    "SwarmTaskOutcome",
    "SwarmTaskSpec",
    "get_swarm_orchestrator",
    "reset_swarm_orchestrator",
]
