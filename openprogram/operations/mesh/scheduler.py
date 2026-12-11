"""Constraint-aware heterogeneous multi-computer compute scheduler & GPU/RAM lease bin-packer."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import threading
from typing import Any, Callable

from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store

_DEFAULT_SCHEDULER: MeshComputeScheduler | None = None
_SCHED_LOCK = threading.Lock()


class MeshSchedulingError(RuntimeError):
    """Raised when no eligible node satisfies hard placement constraints or lease reservation."""

    def __init__(self, message: str, *, candidates: tuple[PlacementCandidateScore, ...] = ()) -> None:
        super().__init__(message)
        self.candidates = candidates


def _validate_non_bool_float(val: Any, name: str, *, minimum: float = 0.0) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be numeric")
    num = float(val)
    if not math.isfinite(num) or num < minimum:
        raise ValueError(f"{name} must be finite and >= {minimum}")
    return num


def _validate_non_bool_int(val: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer")
    if val < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return int(val)


@dataclass(frozen=True)
class PlacementSpec:
    """Hardware, OS, toolchain, locality, residency, GPU & cloud-burst placement constraints."""

    os: str | None = None
    arch: str | None = None
    min_cpu_cores: int = 0
    min_ram_gb: float = 0.0
    min_gpu_vram_gb: float = 0.0
    gpu_count: int = 0
    exclusive_gpu: bool = False
    min_disk_free_gb: float = 0.0
    required_tools: tuple[str, ...] = ()
    data_residency_region: str | None = None
    requires_local_repo_fingerprint: str | None = None
    required_labels: dict[str, str] = field(default_factory=dict)
    allow_cloud_burst: bool = True
    max_cloud_cost_per_hr: float | None = None
    preferred_node_id: str | None = None
    avoid_battery: bool = True
    lease_ttl_s: float = 300.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | PlacementSpec | None) -> PlacementSpec:
        if data is None:
            return cls()
        if isinstance(data, PlacementSpec):
            return data
        if not isinstance(data, dict):
            raise ValueError("placement must be an object")
        req_tools_raw = data.get("required_tools") or ()
        if isinstance(req_tools_raw, str):
            req_tools = (req_tools_raw.strip().lower(),) if req_tools_raw.strip() else ()
        elif isinstance(req_tools_raw, (list, tuple)):
            req_tools = tuple(str(t).strip().lower()[:64] for t in req_tools_raw if str(t).strip())
        else:
            raise ValueError("required_tools must be a list of strings")

        req_labels_raw = data.get("required_labels") or {}
        if not isinstance(req_labels_raw, dict):
            raise ValueError("required_labels must be an object")
        req_labels = {
            str(k).strip()[:64]: str(v).strip()[:128]
            for k, v in req_labels_raw.items()
            if str(k).strip()
        }

        max_cost = data.get("max_cloud_cost_per_hr")
        clean_max_cost = (
            _validate_non_bool_float(max_cost, "max_cloud_cost_per_hr", minimum=0.0)
            if max_cost is not None
            else None
        )
        ttl_raw = data.get("lease_ttl_s", 300.0)
        ttl_s = _validate_non_bool_float(ttl_raw, "lease_ttl_s", minimum=1.0)
        if ttl_s > 86_400.0:
            raise ValueError("lease_ttl_s must be <= 86400")

        return cls(
            os=str(data["os"]).strip().lower()[:64] if data.get("os") else None,
            arch=str(data["arch"]).strip().lower()[:64] if data.get("arch") else None,
            min_cpu_cores=_validate_non_bool_int(data.get("min_cpu_cores", 0), "min_cpu_cores", minimum=0),
            min_ram_gb=_validate_non_bool_float(data.get("min_ram_gb", 0.0), "min_ram_gb", minimum=0.0),
            min_gpu_vram_gb=_validate_non_bool_float(data.get("min_gpu_vram_gb", 0.0), "min_gpu_vram_gb", minimum=0.0),
            gpu_count=_validate_non_bool_int(data.get("gpu_count", 0), "gpu_count", minimum=0),
            exclusive_gpu=bool(data.get("exclusive_gpu", False)),
            min_disk_free_gb=_validate_non_bool_float(data.get("min_disk_free_gb", 0.0), "min_disk_free_gb", minimum=0.0),
            required_tools=req_tools,
            data_residency_region=(
                str(data["data_residency_region"]).strip().lower()[:64]
                if data.get("data_residency_region")
                else None
            ),
            requires_local_repo_fingerprint=(
                str(data["requires_local_repo_fingerprint"]).strip()[:128]
                if data.get("requires_local_repo_fingerprint")
                else None
            ),
            required_labels=req_labels,
            allow_cloud_burst=bool(data.get("allow_cloud_burst", True)),
            max_cloud_cost_per_hr=clean_max_cost,
            preferred_node_id=(
                str(data["preferred_node_id"]).strip()[:128]
                if data.get("preferred_node_id")
                else None
            ),
            avoid_battery=bool(data.get("avoid_battery", True)),
            lease_ttl_s=ttl_s,
        )


@dataclass(frozen=True)
class PlacementCandidateScore:
    """Eligibility and deterministic bin-packing score explanation for a candidate node."""

    node_id: str
    eligible: bool
    score: float
    reasons: tuple[str, ...] = ()
    rejection_reasons: tuple[str, ...] = ()
    selected_gpu_indices: tuple[int, ...] = ()
    is_cloud_burst: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlacementDecision:
    """Chosen mesh compute node, candidate breakdown & reserved compute lease."""

    node_id: str
    score: float
    lease: dict[str, Any] | None
    candidates: tuple[PlacementCandidateScore, ...]
    is_local: bool
    is_cloud_burst: bool
    selected_gpu_indices: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "score": self.score,
            "lease": self.lease,
            "candidates": [c.to_dict() for c in self.candidates],
            "is_local": self.is_local,
            "is_cloud_burst": self.is_cloud_burst,
            "selected_gpu_indices": list(self.selected_gpu_indices),
        }


class MeshComputeScheduler:
    """Schedules agent turns, tools, sandboxes & swarm DAG nodes across heterogeneous paired machines."""

    def __init__(self, store: MeshStateStore | None = None) -> None:
        self._store = store

    def store(self) -> MeshStateStore:
        return self._store if self._store is not None else get_mesh_state_store()

    def _repo_fingerprints_by_node(self, st: MeshStateStore) -> dict[str, set[str]]:
        fps: dict[str, set[str]] = {}
        for proj in st.list_unified_projects():
            nid = str(proj.get("owner_node_id") or "")
            fp = str(proj.get("repo_fingerprint") or "").strip()
            if nid and fp:
                fps.setdefault(nid, set()).add(fp)
        return fps

    def inventory(
        self,
        *,
        include_stale: bool = False,
        max_age_s: float = 600.0,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return merged cluster hardware, lease headroom, and repo locality inventory."""
        st = self.store()
        st.expire_stale_compute_leases(now=now)
        ident = st.get_identity()
        peers = {p.node_id: p for p in st.list_peers()}
        tele_rows = st.list_node_telemetry(max_age_s=None if include_stale else max_age_s, now=now)
        leases = st.list_compute_leases(status="active")
        repos_by_node = self._repo_fingerprints_by_node(st)

        leases_by_node: dict[str, list[dict[str, Any]]] = {}
        for lease in leases:
            leases_by_node.setdefault(str(lease["node_id"]), []).append(lease)

        out: list[dict[str, Any]] = []
        for tele in tele_rows:
            nid = str(tele["node_id"])
            is_local = nid == ident.node_id
            if not is_local and st.is_revoked(nid):
                continue
            peer = peers.get(nid)
            is_burst = bool(tele.get("is_cloud_burst"))
            if not is_local and not is_burst:
                if peer is None or peer.status in {"offline", "revoked"}:
                    continue
            active_leases = leases_by_node.get(nid, [])
            used_cpu = sum(int(x.get("cpu_cores_reserved") or 0) for x in active_leases)
            used_ram = sum(int(x.get("ram_mb_reserved") or 0) for x in active_leases)
            used_vram = sum(float(x.get("vram_gb_reserved") or 0.0) for x in active_leases)
            excl_gpus: set[int] = set()
            booked_gpus: set[int] = set()
            for x in active_leases:
                g_ids = x.get("gpu_indices") or []
                booked_gpus.update(g_ids)
                if x.get("exclusive_gpu"):
                    excl_gpus.update(g_ids)
            out.append({
                "node_id": nid,
                "is_local": is_local,
                "is_cloud_burst": is_burst,
                "display_name": ident.display_name if is_local else (peer.display_name if peer else nid),
                "permissions": list(peer.permissions) if peer else (["*"] if is_local else ["remote_exec"]),
                "telemetry": tele,
                "active_leases": active_leases,
                "effective_free_cpu_cores": max(0, int(tele.get("cpu_cores") or 0) - used_cpu),
                "effective_free_ram_mb": max(0, int(tele.get("ram_free_mb") or 0) - used_ram),
                "effective_free_vram_gb": round(
                    max(0.0, sum(float(g.get("vram_free_gb") or 0.0) for g in (tele.get("gpu_devices") or ())) - used_vram),
                    3,
                ),
                "exclusive_booked_gpus": sorted(excl_gpus),
                "any_booked_gpus": sorted(booked_gpus),
                "repo_fingerprints": sorted(repos_by_node.get(nid, ())),
            })
        return out

    @staticmethod
    def _select_gpus_for_node(
        node: dict[str, Any],
        spec: PlacementSpec,
    ) -> tuple[bool, tuple[int, ...], str | None]:
        req_gpus = max(int(spec.gpu_count), 1 if (spec.min_gpu_vram_gb > 0.0 or spec.exclusive_gpu) else 0)
        if req_gpus <= 0:
            return True, (), None

        tele = node["telemetry"]
        gpus = tele.get("gpu_devices") or ()
        excl_booked = set(node["exclusive_booked_gpus"])
        any_booked = set(node["any_booked_gpus"])

        eligible_gpus: list[tuple[int, float]] = []
        for g in gpus:
            gidx = int(g.get("index", 0))
            vfree = float(g.get("vram_free_gb") or 0.0)
            if gidx in excl_booked:
                continue
            if spec.exclusive_gpu and gidx in any_booked:
                continue
            if vfree + 1e-6 < spec.min_gpu_vram_gb:
                continue
            eligible_gpus.append((gidx, vfree))

        if len(eligible_gpus) < req_gpus:
            if len(gpus) < req_gpus:
                return False, (), f"gpu_count_insufficient ({len(gpus)} < {req_gpus})"
            if excl_booked or (spec.exclusive_gpu and any_booked):
                return False, (), "gpu_conflict (requested GPUs exclusively leased)"
            return False, (), f"gpu_vram_insufficient (need {spec.min_gpu_vram_gb} GB)"

        # Also enforce total aggregate free VRAM headroom for all requested GPUs
        if spec.min_gpu_vram_gb > 0.0 and node["effective_free_vram_gb"] + 1e-6 < (spec.min_gpu_vram_gb * req_gpus):
            return False, (), f"gpu_vram_headroom_insufficient ({node['effective_free_vram_gb']} GB)"

        # Pick smallest sufficient VRAM GPUs first (tight-fit bin packing)
        eligible_gpus.sort(key=lambda item: (item[1], item[0]))
        chosen = tuple(idx for idx, _ in eligible_gpus[:req_gpus])
        return True, chosen, None

    def evaluate(
        self,
        spec: PlacementSpec | dict[str, Any],
        *,
        now: float | None = None,
    ) -> list[PlacementCandidateScore]:
        """Evaluate every known node against *spec* hard constraints and soft scoring."""
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub

        parsed = PlacementSpec.from_dict(spec)
        nodes = self.inventory(include_stale=False, now=now)
        runtime_snaps = {
            s.node_id: s for s in get_mesh_continuity_hub().list_runtime_snapshots(max_age_s=300.0)
        }
        results: list[PlacementCandidateScore] = []

        for node in nodes:
            nid = str(node["node_id"])
            tele = node["telemetry"]
            is_local = bool(node["is_local"])
            is_burst = bool(node["is_cloud_burst"])
            perms = set(node["permissions"])
            rejects: list[str] = []
            reasons: list[str] = []

            if not is_local and not is_burst and "remote_exec" not in perms:
                rejects.append("missing_remote_exec_permission")
            if is_burst and not parsed.allow_cloud_burst:
                rejects.append("cloud_burst_disallowed")
            if is_burst and parsed.max_cloud_cost_per_hr is not None:
                if float(tele.get("cloud_burst_cost_per_hr") or 0.0) > parsed.max_cloud_cost_per_hr:
                    rejects.append("cloud_cost_exceeded")

            if parsed.os and str(tele.get("os") or "").lower() != parsed.os:
                rejects.append(f"os_mismatch ({tele.get('os')} != {parsed.os})")
            if parsed.arch and str(tele.get("arch") or "").lower() != parsed.arch:
                rejects.append(f"arch_mismatch ({tele.get('arch')} != {parsed.arch})")

            eff_cpu = int(node["effective_free_cpu_cores"])
            if eff_cpu < parsed.min_cpu_cores:
                rejects.append(f"cpu_insufficient ({eff_cpu} < {parsed.min_cpu_cores})")

            eff_ram_mb = int(node["effective_free_ram_mb"])
            req_ram_mb = int(math.ceil(parsed.min_ram_gb * 1024.0))
            if parsed.min_ram_gb > 0.0 and eff_ram_mb < req_ram_mb:
                rejects.append(f"ram_insufficient ({eff_ram_mb}MB < {req_ram_mb}MB)")

            disk_free = float(tele.get("disk_free_gb") or 0.0)
            if parsed.min_disk_free_gb > 0.0 and disk_free < parsed.min_disk_free_gb:
                rejects.append(f"disk_insufficient ({disk_free:.1f}GB < {parsed.min_disk_free_gb:.1f}GB)")

            if parsed.data_residency_region:
                node_reg = str(tele.get("region") or "").lower()
                if node_reg != parsed.data_residency_region:
                    rejects.append(f"residency_mismatch ({node_reg} != {parsed.data_residency_region})")

            node_tools = set(str(r).lower() for r in (tele.get("installed_runtimes") or ()))
            snap = runtime_snaps.get(nid)
            if snap is not None and isinstance(snap.detected_runtimes, dict):
                node_tools.update(
                    str(r).lower() for r in (snap.detected_runtimes.get("installed_runtimes") or ())
                )
            if tele.get("has_docker"):
                node_tools.add("docker")
            if tele.get("has_xcode"):
                node_tools.add("xcode")
                node_tools.add("xcodebuild")
            for req_tool in parsed.required_tools:
                if req_tool not in node_tools:
                    rejects.append(f"missing_tool:{req_tool}")

            node_fps = set(node["repo_fingerprints"])
            if parsed.requires_local_repo_fingerprint and parsed.requires_local_repo_fingerprint not in node_fps:
                rejects.append("missing_repo_fingerprint")

            node_labels = tele.get("labels") or {}
            for lk, lv in parsed.required_labels.items():
                if str(node_labels.get(lk, "")) != lv:
                    rejects.append(f"label_mismatch:{lk}")

            gpu_ok, chosen_gpus, gpu_err = self._select_gpus_for_node(node, parsed)
            if not gpu_ok and gpu_err:
                rejects.append(gpu_err)

            if rejects:
                results.append(
                    PlacementCandidateScore(
                        node_id=nid,
                        eligible=False,
                        score=-1000.0,
                        reasons=(),
                        rejection_reasons=tuple(rejects),
                        selected_gpu_indices=(),
                        is_cloud_burst=is_burst,
                    )
                )
                continue

            # Weighted soft bin-packing & locality scoring
            score = 50.0
            rtt = max(0.0, float(tele.get("peer_rtt_ms") or 0.0))
            if is_local:
                score += 25.0
                reasons.append("local_zero_rtt")
            else:
                rtt_bonus = max(0.0, 25.0 - min(25.0, rtt / 10.0))
                score += rtt_bonus
                reasons.append(f"rtt_bonus:+{rtt_bonus:.1f}")

            ram_total = max(1, int(tele.get("ram_total_mb") or 1))
            headroom_ratio = min(1.0, float(eff_ram_mb) / float(ram_total))
            load_penalty = min(15.0, float(tele.get("cpu_load_1m") or 0.0) * 1.5)
            headroom_pts = headroom_ratio * 20.0 - load_penalty
            score += headroom_pts
            reasons.append(f"headroom:{headroom_pts:+.1f}")

            if parsed.requires_local_repo_fingerprint and parsed.requires_local_repo_fingerprint in node_fps:
                score += 20.0
                reasons.append("repo_locality:+20.0")

            if parsed.preferred_node_id and nid == parsed.preferred_node_id:
                score += 15.0
                reasons.append("preferred_node:+15.0")

            if parsed.avoid_battery and tele.get("on_battery"):
                score -= 30.0
                reasons.append("on_battery:-30.0")

            if is_burst:
                cost = max(0.0, float(tele.get("cloud_burst_cost_per_hr") or 0.0))
                burst_pen = 20.0 + min(30.0, cost * 10.0)
                score -= burst_pen
                reasons.append(f"cloud_burst_cost:-{burst_pen:.1f}")

            results.append(
                PlacementCandidateScore(
                    node_id=nid,
                    eligible=True,
                    score=round(score, 4),
                    reasons=tuple(reasons),
                    rejection_reasons=(),
                    selected_gpu_indices=chosen_gpus,
                    is_cloud_burst=is_burst,
                )
            )

        results.sort(key=lambda c: (not c.eligible, -c.score, c.node_id))
        return results

    def schedule(
        self,
        spec: PlacementSpec | dict[str, Any],
        *,
        job_id: str,
        workspace_id: str = "default",
        owner_node_id: str | None = None,
        reserve: bool = True,
        now: float | None = None,
    ) -> PlacementDecision:
        """Select optimal node and atomically reserve an exclusive/shared compute lease."""
        parsed = PlacementSpec.from_dict(spec)
        candidates = tuple(self.evaluate(parsed, now=now))
        eligible = [c for c in candidates if c.eligible]
        if not eligible:
            summary = "; ".join(f"{c.node_id}: {', '.join(c.rejection_reasons)}" for c in candidates) or "no nodes in inventory"
            raise MeshSchedulingError(f"no eligible mesh node satisfies placement constraints ({summary})", candidates=candidates)

        st = self.store()
        ident = st.get_identity()
        eff_owner = str(owner_node_id or ident.node_id).strip() or ident.node_id
        req_ram_mb = int(math.ceil(parsed.min_ram_gb * 1024.0))

        last_err: Exception | None = None
        for cand in eligible:
            req_vram = (
                float(parsed.min_gpu_vram_gb) * max(1, len(cand.selected_gpu_indices) or parsed.gpu_count or 1)
                if parsed.min_gpu_vram_gb > 0
                else 0.0
            )
            lease: dict[str, Any] | None = None
            if reserve:
                try:
                    lease = st.acquire_compute_lease(
                        node_id=cand.node_id,
                        owner_node_id=eff_owner,
                        job_id=job_id,
                        workspace_id=workspace_id,
                        cpu_cores_reserved=parsed.min_cpu_cores,
                        ram_mb_reserved=req_ram_mb,
                        gpu_indices=cand.selected_gpu_indices,
                        vram_gb_reserved=req_vram,
                        exclusive_gpu=parsed.exclusive_gpu,
                        ttl_s=parsed.lease_ttl_s,
                        now=now,
                    )
                except ValueError as exc:
                    last_err = exc
                    continue
            return PlacementDecision(
                node_id=cand.node_id,
                score=cand.score,
                lease=lease,
                candidates=candidates,
                is_local=(cand.node_id == ident.node_id),
                is_cloud_burst=cand.is_cloud_burst,
                selected_gpu_indices=cand.selected_gpu_indices,
            )

        raise MeshSchedulingError(
            f"failed to reserve lease on eligible nodes: {last_err}",
            candidates=candidates,
        )

    def release(self, lease_id: str, *, reason: str = "released", now: float | None = None) -> dict[str, Any] | None:
        return self.store().release_compute_lease(lease_id, reason=reason, now=now)

    def reap_stale_leases(self, *, now: float | None = None) -> int:
        return self.store().expire_stale_compute_leases(now=now)

    def make_swarm_placement_resolver(self) -> Callable[[Any, dict[str, Any]], dict[str, Any] | None]:
        """Return a callback compatible with ``DistributedSwarmOrchestrator`` (layer-clean IoC)."""

        def _resolve(spec: Any, ctx: dict[str, Any]) -> dict[str, Any] | None:
            raw_placement = getattr(spec, "placement", None)
            if not raw_placement:
                return None
            job_id = f"{ctx.get('swarm_id', 'swarm')}:{getattr(spec, 'task_id', 'task')}"
            ws = str(ctx.get("workspace_id") or "default")
            decision = self.schedule(raw_placement, job_id=job_id, workspace_id=ws, reserve=True)
            return decision.to_dict()

        return _resolve


def get_mesh_compute_scheduler(store: MeshStateStore | None = None) -> MeshComputeScheduler:
    global _DEFAULT_SCHEDULER
    if store is not None:
        return MeshComputeScheduler(store=store)
    with _SCHED_LOCK:
        if _DEFAULT_SCHEDULER is None:
            _DEFAULT_SCHEDULER = MeshComputeScheduler()
        return _DEFAULT_SCHEDULER


def reset_mesh_compute_scheduler() -> None:
    global _DEFAULT_SCHEDULER
    with _SCHED_LOCK:
        _DEFAULT_SCHEDULER = None


__all__ = [
    "MeshComputeScheduler",
    "MeshSchedulingError",
    "PlacementCandidateScore",
    "PlacementDecision",
    "PlacementSpec",
    "get_mesh_compute_scheduler",
    "reset_mesh_compute_scheduler",
]
