"""Cluster-wide worker fleet registry, heartbeat health checks, and graceful drain."""
from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass, field, replace
import json
import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Sequence
import uuid

from openprogram.host._platform import background_passes, changes
from openprogram.host._platform.processes import process_alive
from openprogram.state.backend_adapter import get_state_backend_adapter
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import configured_relational_dialect

_log = logging.getLogger(__name__)
_FLEET_NS = "worker_fleet"
_DRAIN_NS = "fleet_drain"
#: Signalled when a Worker may have been ordered to drain, or the order taken back.
DRAIN_TOPIC = "fleet.drain"


def _join_hb(stop_evt: threading.Event | None, t: threading.Thread | None) -> None:
    if stop_evt is not None:
        stop_evt.set()
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=1.0)


@dataclass(frozen=True)
class WorkerNodeInfo:
    """Live registration record for one backend worker node."""

    worker_id: str
    host: str
    pid: int
    version: str = ""
    capabilities: tuple[str, ...] = ()
    active_jobs: int = 0
    max_concurrency: int = 16
    draining: bool = False
    started_at: float = 0.0
    heartbeat_at: float = 0.0
    ttl_s: float = 30.0
    region: str = ""
    zone: str = ""
    gpu_type: str = ""
    gpu_count: int = 0
    labels: dict[str, str] = field(default_factory=dict)

    def is_healthy(self, now: float | None = None) -> bool:
        """It reported itself lately. A Worker alone on its computer (``ttl_s`` 0) reports to
        nobody and lives as long as its process."""
        if self.ttl_s <= 0:
            return self.host == socket.gethostname() and process_alive(self.pid)
        t = time.time() if now is None else float(now)
        return (self.heartbeat_at + max(1.0, float(self.ttl_s))) > t

    def to_dict(self, *, now: float | None = None) -> dict[str, Any]:
        d = asdict(self)
        d["capabilities"] = list(self.capabilities)
        d["labels"] = dict(self.labels)
        d["healthy"] = self.is_healthy(now=now)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkerNodeInfo:
        caps = tuple(str(c) for c in (data.get("capabilities") or ()) if str(c).strip())
        raw_labels = data.get("labels")
        clean_labels = (
            {str(k): str(v) for k, v in raw_labels.items() if str(k).strip()}
            if isinstance(raw_labels, dict)
            else {}
        )
        return cls(
            worker_id=str(data.get("worker_id") or ""),
            host=str(data.get("host") or ""),
            pid=int(data.get("pid") or 0),
            version=str(data.get("version") or ""),
            capabilities=caps,
            active_jobs=max(0, int(data.get("active_jobs") or 0)),
            max_concurrency=max(1, int(data.get("max_concurrency") or 16)),
            draining=bool(data.get("draining", False)),
            started_at=float(data.get("started_at") or 0.0),
            heartbeat_at=float(data.get("heartbeat_at") or 0.0),
            ttl_s=max(0.0, float(data["ttl_s"] if data.get("ttl_s") is not None else 30.0)),
            region=str(data.get("region") or "").strip().lower(),
            zone=str(data.get("zone") or "").strip().lower(),
            gpu_type=str(data.get("gpu_type") or "").strip().lower(),
            gpu_count=max(0, int(data.get("gpu_count") or 0)),
            labels=clean_labels,
        )


class WorkerRegistry:
    """Cluster-shared worker liveness, capacity selection, and drain registry.

    Workers that share their coordination store report to each other every few
    seconds (:meth:`start_heartbeat_loop`). A Worker alone on its computer has
    nobody to report to: :meth:`keep` holds its entry in memory, and the store
    is written at its start, a drain and its stop. A drain another process
    orders reaches it through a watch on the store's file.
    """

    def __init__(self, *, adapter: Any = None, clock=time.time) -> None:
        self._adapter = adapter
        self._clock = clock
        self._lock = threading.Lock()
        self._hb_stop: threading.Event | None = None
        self._hb_thread: threading.Thread | None = None
        #: This process's own entry when it is kept in memory, and what counts its jobs.
        self._own: WorkerNodeInfo | None = None
        self._own_jobs: Callable[[], int] | None = None

    def keep(self, worker_id: str, *, active_jobs_fn: Callable[[], int] | None = None) -> None:
        """Hold this process's registered Worker in memory: no other reads or writes the store."""
        info = self._decode(self._kv().get(_FLEET_NS, worker_id))
        if info is None:
            raise KeyError(f"{worker_id} is not registered")
        info = replace(info, ttl_s=0.0)
        self._kv().set(_FLEET_NS, worker_id, self._encode(info))
        with self._lock:
            self._own, self._own_jobs = info, active_jobs_fn
        path = getattr(self._kv(), "path", None)
        if path is not None and str(path) != ":memory:":
            changes.watch_database(path, DRAIN_TOPIC)
        for wid in self._kv().list_prefix(_FLEET_NS, ""):
            # Left by a Worker that ended without saying so.
            other = self._decode(self._kv().get(_FLEET_NS, wid))
            if wid != worker_id and other is not None and other.ttl_s <= 0 and not other.is_healthy():
                self.deregister(wid)

    def _kept(self) -> WorkerNodeInfo | None:
        with self._lock:
            info, count = self._own, self._own_jobs
        if info is None:
            return None
        jobs = 0
        if count is not None:
            try:
                jobs = max(0, int(count()))
            except Exception:  # noqa: BLE001 - the Worker is there all the same
                _log.debug("active job count failed", exc_info=True)
        # The host by its name now: a computer that changes networks may be given another.
        return replace(info, host=socket.gethostname(), active_jobs=jobs, heartbeat_at=float(self._clock()))

    def read_drain(self) -> None:
        """Take over a drain another process ordered or took back for this Worker."""
        with self._lock:
            info = self._own
        if info is None:
            return
        ordered = self._kv().get(_DRAIN_NS, info.worker_id) is not None
        with self._lock:
            if self._own is not None:
                self._own = replace(self._own, draining=ordered)

    def _kv(self) -> Any:
        return self._adapter if self._adapter is not None else get_state_backend_adapter()

    @staticmethod
    def _encode(info: WorkerNodeInfo) -> bytes:
        d = asdict(info)
        d["capabilities"] = list(info.capabilities)
        return json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    @staticmethod
    def _decode(raw: bytes | None) -> WorkerNodeInfo | None:
        if raw is None:
            return None
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (TypeError, ValueError):
            return None
        return WorkerNodeInfo.from_dict(obj) if isinstance(obj, dict) else None

    def register(
        self,
        worker_id: str | None = None,
        *,
        host: str | None = None,
        pid: int | None = None,
        version: str = "",
        capabilities: Sequence[str] = (),
        max_concurrency: int = 16,
        ttl_s: float = 30.0,
        region: str = "",
        zone: str = "",
        gpu_type: str = "",
        gpu_count: int = 0,
        labels: dict[str, str] | None = None,
    ) -> WorkerNodeInfo:
        now = float(self._clock())
        wid = str(worker_id or f"worker-{uuid.uuid4().hex[:12]}").strip()
        eff_ttl = max(1.0, float(ttl_s))
        clean_labels = (
            {str(k).strip(): str(v).strip() for k, v in labels.items() if str(k).strip()}
            if isinstance(labels, dict)
            else {}
        )
        info = WorkerNodeInfo(
            worker_id=wid,
            host=str(host or socket.gethostname()),
            pid=int(os.getpid() if pid is None else pid),
            version=str(version or ""),
            capabilities=tuple(dict.fromkeys(str(c).strip() for c in capabilities if str(c).strip())),
            active_jobs=0,
            max_concurrency=max(1, int(max_concurrency)),
            draining=False,
            started_at=now,
            heartbeat_at=now,
            ttl_s=eff_ttl,
            region=str(region or "").strip().lower(),
            zone=str(zone or "").strip().lower(),
            gpu_type=str(gpu_type or "").strip().lower(),
            gpu_count=max(0, int(gpu_count or 0)),
            labels=clean_labels,
        )
        self._kv().set(_FLEET_NS, wid, self._encode(info), ttl_s=eff_ttl * 2.0)
        with contextlib.suppress(Exception):
            self._kv().delete(_DRAIN_NS, wid)
        return info

    def get(self, worker_id: str) -> WorkerNodeInfo | None:
        own = self._kept()
        if own is not None and own.worker_id == str(worker_id):
            return own
        return self._decode(self._kv().get(_FLEET_NS, str(worker_id)))

    def heartbeat(
        self,
        worker_id: str,
        *,
        active_jobs: int | None = None,
        draining: bool | None = None,
        ttl_s: float | None = None,
    ) -> WorkerNodeInfo | None:
        wid = str(worker_id)
        kv = self._kv()
        with self._lock:
            cur = self._decode(kv.get(_FLEET_NS, wid))
            if cur is None:
                return None
            sticky_drain = False
            if draining is True:
                kv.set(_DRAIN_NS, wid, b"1", ttl_s=86_400.0)
                sticky_drain = True
            elif draining is False:
                with contextlib.suppress(Exception):
                    kv.delete(_DRAIN_NS, wid)
            else:
                sticky_drain = kv.get(_DRAIN_NS, wid) is not None
            now = float(self._clock())
            eff_ttl = max(1.0, float(ttl_s)) if ttl_s is not None else cur.ttl_s
            updated = WorkerNodeInfo(
                worker_id=cur.worker_id,
                host=cur.host,
                pid=cur.pid,
                version=cur.version,
                capabilities=cur.capabilities,
                active_jobs=cur.active_jobs if active_jobs is None else max(0, int(active_jobs)),
                max_concurrency=cur.max_concurrency,
                draining=(cur.draining or sticky_drain) if draining is None else bool(draining),
                started_at=cur.started_at,
                heartbeat_at=now,
                ttl_s=eff_ttl,
                region=cur.region,
                zone=cur.zone,
                gpu_type=cur.gpu_type,
                gpu_count=cur.gpu_count,
                labels=dict(cur.labels),
            )
            kv.set(_FLEET_NS, wid, self._encode(updated), ttl_s=eff_ttl * 2.0 if eff_ttl > 0 else None)
            own = self._own is not None and self._own.worker_id == wid
            if own:
                self._own = updated
        if own:
            changes.signal(DRAIN_TOPIC)
        return updated

    def mark_draining(self, worker_id: str) -> WorkerNodeInfo | None:
        return self.heartbeat(worker_id, draining=True)

    def deregister(self, worker_id: str) -> bool:
        with self._lock:
            if self._own is not None and self._own.worker_id == str(worker_id):
                self._own = self._own_jobs = None
        with contextlib.suppress(Exception):
            self._kv().delete(_DRAIN_NS, str(worker_id))
        return bool(self._kv().delete(_FLEET_NS, str(worker_id)))

    def list_workers(self, *, include_stale: bool = False) -> list[WorkerNodeInfo]:
        kv = self._kv()
        now = float(self._clock())
        own = self._kept()
        if own is not None:
            return [own]  # Alone in its store: nobody else is listed there.
        out: list[WorkerNodeInfo] = []
        for wid in kv.list_prefix(_FLEET_NS, ""):
            info = self._decode(kv.get(_FLEET_NS, wid))
            if info is None:
                continue
            if include_stale or info.is_healthy(now=now):
                out.append(info)
        return sorted(out, key=lambda w: w.worker_id)

    def select_worker(
        self,
        *,
        capability: str | None = None,
        region: str | None = None,
        zone: str | None = None,
        require_gpu: bool = False,
        gpu_type: str | None = None,
        min_gpus: int = 0,
        labels: dict[str, str] | None = None,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> WorkerNodeInfo | None:
        now = float(self._clock())
        cap = str(capability).strip() if capability else None
        req_region = str(region).strip().lower() if isinstance(region, str) and region.strip() else None
        req_zone = str(zone).strip().lower() if isinstance(zone, str) and zone.strip() else None
        req_gtype = str(gpu_type).strip().lower() if isinstance(gpu_type, str) and gpu_type.strip() else None
        need_gpus = max(1 if require_gpu else 0, int(min_gpus or 0))
        req_labels = (
            {str(k).strip(): str(v).strip() for k, v in labels.items() if str(k).strip()}
            if isinstance(labels, dict)
            else {}
        )

        allowed_regions_set: set[str] | None = None
        if org_id or workspace_id:
            from openprogram.state import org_hierarchy

            db_exists = (
                org_hierarchy._DEFAULT_HIERARCHY is not None
                or configured_relational_dialect() == "postgres"
                or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
            )
            if db_exists:
                pol = org_hierarchy.get_org_hierarchy_store().resolve_policy(
                    org_id=org_id,
                    workspace_id=workspace_id,
                )
                if pol.allowed_regions is not None:
                    allowed_regions_set = {r.lower() for r in pol.allowed_regions}
                    if pol.data_residency_region:
                        pin = pol.data_residency_region.lower()
                        allowed_regions_set = allowed_regions_set & {pin}
                elif pol.data_residency_region:
                    allowed_regions_set = {pol.data_residency_region.lower()}

        if allowed_regions_set is not None:
            if not allowed_regions_set:
                return None
            if req_region is not None and req_region not in allowed_regions_set:
                return None

        candidates: list[WorkerNodeInfo] = []
        for w in self.list_workers(include_stale=False):
            if not w.is_healthy(now=now) or w.draining:
                continue
            if w.active_jobs >= w.max_concurrency:
                continue
            if cap and cap not in w.capabilities:
                continue
            if allowed_regions_set is not None and w.region not in allowed_regions_set:
                continue
            if req_region is not None and w.region != req_region:
                continue
            if req_zone is not None and w.zone != req_zone:
                continue
            if need_gpus > 0 and w.gpu_count < need_gpus:
                continue
            if req_gtype is not None and w.gpu_type != req_gtype:
                continue
            if req_labels and any(w.labels.get(lk) != lv for lk, lv in req_labels.items()):
                continue
            candidates.append(w)
        if not candidates:
            return None
        candidates.sort(key=lambda w: (w.active_jobs / max(1, w.max_concurrency), w.active_jobs, w.worker_id))
        return candidates[0]

    def cluster_summary(self, *, queues: Sequence[str] = ("workflows",)) -> dict[str, Any]:
        now = float(self._clock())
        all_workers = self.list_workers(include_stale=True)
        healthy = [w for w in all_workers if w.is_healthy(now=now)]
        draining = [w for w in healthy if w.draining]
        kv = self._kv()
        q_depths: dict[str, dict[str, int]] = {}
        q_fn = getattr(kv, "queue_depth", None)
        if callable(q_fn):
            for q in queues:
                try:
                    q_depths[str(q)] = dict(q_fn(str(q)))
                except Exception:
                    _log.debug("queue_depth probe failed for %s", q, exc_info=True)
        return {
            "total": len(all_workers),
            "healthy": len(healthy),
            "draining": len(draining),
            "ready": len(healthy) - len(draining),
            "active_jobs": sum(w.active_jobs for w in healthy),
            "total_capacity": sum(w.max_concurrency for w in healthy if not w.draining),
            "queues": q_depths,
        }

    def start_heartbeat_loop(
        self,
        worker_id: str,
        *,
        interval_s: float = 10.0,
        active_jobs_fn: Callable[[], int] | None = None,
    ) -> threading.Event:
        interval = max(0.5, float(interval_s))
        with self._lock:
            old_evt, old_t = self._detach_hb_locked()
        _join_hb(old_evt, old_t)
        with self._lock:
            stop_evt = threading.Event()
            self._hb_stop = stop_evt

            def _loop() -> None:
                while not background_passes.wait(stop_evt, interval):
                    try:
                        active = int(active_jobs_fn()) if callable(active_jobs_fn) else None
                        self.heartbeat(worker_id, active_jobs=active)
                    except Exception:
                        _log.debug("worker fleet heartbeat failed for %s", worker_id, exc_info=True)

            t = threading.Thread(target=_loop, daemon=True, name=f"openprogram-fleet-hb-{worker_id}")
            t.start()
            self._hb_thread = t
            return stop_evt

    def _detach_hb_locked(self) -> tuple[threading.Event | None, threading.Thread | None]:
        stop_evt = self._hb_stop
        t = self._hb_thread
        self._hb_stop = None
        self._hb_thread = None
        return stop_evt, t

    def stop_heartbeat_loop(self) -> None:
        with self._lock:
            stop_evt, t = self._detach_hb_locked()
        _join_hb(stop_evt, t)


_FLEET_LOCK = threading.Lock()
_DEFAULT_FLEET: WorkerRegistry | None = None


def get_worker_registry() -> WorkerRegistry:
    global _DEFAULT_FLEET
    with _FLEET_LOCK:
        if _DEFAULT_FLEET is None:
            _DEFAULT_FLEET = WorkerRegistry()
        return _DEFAULT_FLEET


def reset_worker_registry() -> None:
    global _DEFAULT_FLEET
    with _FLEET_LOCK:
        inst = _DEFAULT_FLEET
        _DEFAULT_FLEET = None
    if inst is not None:
        inst.stop_heartbeat_loop()


__all__ = [
    "WorkerNodeInfo",
    "WorkerRegistry",
    "get_worker_registry",
    "reset_worker_registry",
]
