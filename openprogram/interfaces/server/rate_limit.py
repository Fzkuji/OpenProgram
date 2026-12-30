"""Per-tenant / per-principal token-bucket rate limiting and concurrency quotas."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
import threading
import time
from typing import Any, Callable, Iterator
import uuid

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TenantQuotaPolicy:
    rpm: int = 120
    burst: int = 30
    max_concurrent: int = 16
    tpm: int = 0  # 0 disables rolling token-per-minute quota.


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    remaining: int
    limit: int
    reset_after_s: float
    retry_after_s: float
    reason: str | None = None

    def headers(self) -> dict[str, str]:
        hdrs = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(0, self.remaining)),
            "X-RateLimit-Reset": str(max(0, int(math.ceil(self.reset_after_s)))),
        }
        if not self.allowed and self.retry_after_s > 0:
            hdrs["Retry-After"] = str(max(1, int(math.ceil(self.retry_after_s))))
        return hdrs


@dataclass
class _TenantBucketState:
    tokens: float
    last_refill: float
    last_seen: float = 0.0
    inflight: int = 0
    token_events: deque[tuple[float, int]] = field(default_factory=deque)


def _running_event_loop() -> Any:
    import asyncio

    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _consume_future_exc(fut: Any) -> None:
    try:
        fut.result()
    except Exception:
        _log.debug("background quota sync failed", exc_info=True)


def _quota_file_signature(db_path: Any) -> tuple[int, int, int, int] | None:
    if db_path is None:
        return None
    raw = str(db_path)
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    try:
        st = os.stat(raw)
    except OSError:
        return None
    try:
        wal = os.stat(f"{raw}-wal")
        wal_mtime, wal_size = wal.st_mtime_ns, wal.st_size
    except OSError:
        wal_mtime, wal_size = 0, 0
    return (st.st_mtime_ns, st.st_size, wal_mtime, wal_size)


class TenantRateLimiter:
    """Thread-safe RPM token bucket, concurrent slot tracker, and TPM quota enforcer."""

    def __init__(
        self,
        *,
        default_policy: TenantQuotaPolicy | None = None,
        tenant_policies: dict[str, TenantQuotaPolicy] | None = None,
        clock: Callable[[], float] | None = None,
        max_tenants: int = 10_000,
        counter_adapter: Any = None,
    ) -> None:
        self._default_policy = default_policy or TenantQuotaPolicy()
        self._policies: dict[str, TenantQuotaPolicy] = dict(tenant_policies or {})
        self._clock = clock or time.monotonic
        self._max_tenants = max(1, int(max_tenants))
        self._counter_adapter = counter_adapter
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._bg_sync_lock = threading.Lock()
        self._bg_sync_inflight: bool = False
        self._states: dict[str, _TenantBucketState] = {}
        self._managed_tenants: set[str] = set()
        self._quota_version: str = ""
        self._quota_checked_at: float = 0.0
        self._quota_file_sig: tuple[int, int, int, int] | None = None
        self._quota_store_id: int | None = None
        self._mutation_seq: int = 0
        self._manual_policy_seq: dict[str, int] = {}
        self._worker_tag: str = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._slot_owners: dict[str, deque[str]] = {}

    @staticmethod
    def _inflight_bucket_hash(bucket_id: str) -> str:
        return hashlib.sha256(bucket_id.encode("utf-8")).hexdigest()[:24]

    def _cluster_inflight_count(self, bucket_id: str, local_inflight: int) -> int:
        if self._counter_adapter is None or not hasattr(self._counter_adapter, "list_prefix"):
            return local_inflight
        total = local_inflight
        now_wall = time.time()
        bhash = self._inflight_bucket_hash(bucket_id)
        local_suffix = f":{self._worker_tag}"
        try:
            for key in self._counter_adapter.list_prefix("rl_inflight", f"{bhash}:"):
                if key.endswith(local_suffix):
                    continue
                raw = self._counter_adapter.get("rl_inflight", key)
                if not raw:
                    continue
                rec = json.loads(raw.decode("utf-8"))
                if isinstance(rec, dict) and (now_wall - float(rec.get("ts") or 0.0)) <= 120.0:
                    total += max(0, int(rec.get("inflight") or 0))
        except Exception:
            _log.debug("cluster inflight lookup failed for %s", bucket_id, exc_info=True)
        return total

    def _sync_worker_inflight(self, bucket_id: str, inflight: int) -> None:
        if self._counter_adapter is None or not hasattr(self._counter_adapter, "set"):
            return
        k = f"{self._inflight_bucket_hash(bucket_id)}:{self._worker_tag}"
        try:
            if inflight <= 0:
                self._counter_adapter.delete("rl_inflight", k)
            else:
                raw = json.dumps({"inflight": inflight, "ts": time.time()}).encode("utf-8")
                self._counter_adapter.set("rl_inflight", k, raw, ttl_s=120.0)
        except Exception:
            _log.debug("cluster inflight sync failed for %s", bucket_id, exc_info=True)

    def set_default_policy(self, policy: TenantQuotaPolicy) -> None:
        with self._lock:
            self._default_policy = policy

    def set_policy(self, tenant_id: str, policy: TenantQuotaPolicy) -> None:
        with self._lock:
            self._policies[tenant_id] = policy
            self._managed_tenants.discard(tenant_id)
            self._mutation_seq += 1
            self._manual_policy_seq[tenant_id] = self._mutation_seq
            state = self._states.get(tenant_id)
            if state is not None:
                state.tokens = min(float(policy.burst), state.tokens)

    def delete_policy(self, tenant_id: str) -> bool:
        with self._lock:
            existed = tenant_id in self._policies
            self._policies.pop(tenant_id, None)
            self._managed_tenants.discard(tenant_id)
            self._mutation_seq += 1
            self._manual_policy_seq[tenant_id] = self._mutation_seq
            return existed

    def snapshot_policies(self) -> dict[str, dict[str, Any]]:
        self._maybe_sync_quotas(force=False)
        with self._lock:
            return {
                tid: {
                    "rpm": p.rpm,
                    "burst": p.burst,
                    "max_concurrent": p.max_concurrent,
                    "tpm": p.tpm,
                }
                for tid, p in self._policies.items()
            }

    def _run_background_sync(self) -> None:
        try:
            self.sync_from_quota_store(force=False)
        finally:
            with self._bg_sync_lock:
                self._bg_sync_inflight = False

    def _maybe_schedule_quota_sync(self, loop: Any = None) -> bool:
        if (time.monotonic() - self._quota_checked_at) < 2.0:
            return False
        if loop is None:
            loop = _running_event_loop()
            if loop is None:
                return False
        with self._bg_sync_lock:
            if self._bg_sync_inflight:
                return False
            self._bg_sync_inflight = True
        try:
            fut = loop.run_in_executor(None, self._run_background_sync)
            fut.add_done_callback(_consume_future_exc)
            return True
        except Exception:
            with self._bg_sync_lock:
                self._bg_sync_inflight = False
            return False

    def _maybe_sync_quotas(self, *, force: bool = False) -> int:
        now_m = time.monotonic()
        if not force and (now_m - self._quota_checked_at) < 2.0:
            return 0
        if not force:
            loop = _running_event_loop()
            if loop is not None:
                self._maybe_schedule_quota_sync(loop)
                return 0
        return self.sync_from_quota_store(force=force)

    def sync_from_quota_store(self, *, force: bool = False) -> int:
        """Refresh managed tenant quotas without holding ``self._lock`` across I/O."""
        with self._sync_lock:
            now_m = time.monotonic()
            if not force and (now_m - self._quota_checked_at) < 2.0:
                return 0
            with self._lock:
                start_seq = self._mutation_seq
                prev_version = self._quota_version
                prev_sig = self._quota_file_sig
                prev_store_id = self._quota_store_id
            try:
                from openprogram.state import tenant_quotas
                from openprogram.state.backend_adapter import distributed_coordination_enabled
                from openprogram.state.paths import get_state_dir
                from openprogram.state.relational import configured_relational_dialect

                is_remote_backend = (
                    configured_relational_dialect() == "postgres"
                    or distributed_coordination_enabled()
                )
                existing_store = tenant_quotas._DEFAULT_QUOTA_STORE
                default_db_path = (
                    getattr(existing_store, "db_path", None)
                    if existing_store is not None
                    else (get_state_dir() / "identity" / "tenant_quotas.sqlite")
                )
                file_sig = None if is_remote_backend else _quota_file_signature(default_db_path)

                if not force and not is_remote_backend:
                    if existing_store is None and file_sig is None:
                        self._quota_checked_at = time.monotonic()
                        return 0
                    if (
                        prev_version
                        and file_sig is not None
                        and file_sig == prev_sig
                        and (
                            existing_store is None
                            or (
                                id(existing_store) == prev_store_id
                                and getattr(existing_store, "_loaded", False)
                                and getattr(existing_store, "_local_version", "") == prev_version
                            )
                        )
                    ):
                        self._quota_checked_at = time.monotonic()
                        return 0

                store = tenant_quotas.get_tenant_quota_store()
                store_id = id(store)
                if not is_remote_backend:
                    file_sig = _quota_file_signature(getattr(store, "db_path", None))
                file_changed = (
                    not is_remote_backend
                    and prev_sig is not None
                    and file_sig != prev_sig
                )
                if file_changed:
                    inv = getattr(store, "invalidate_cache", None)
                    if callable(inv):
                        inv()
                ver = store.current_version()
                if (
                    not force
                    and not file_changed
                    and ver == prev_version
                    and prev_version
                    and store_id == prev_store_id
                ):
                    with self._lock:
                        self._quota_file_sig = file_sig
                        self._quota_store_id = store_id
                        self._quota_checked_at = time.monotonic()
                    return 0
                rows = store.list_quotas()
                new_managed: set[str] = set()
                new_policies: dict[str, TenantQuotaPolicy] = {}
                for r in rows:
                    tid = str(r.get("tenant_id") or "").strip()
                    if not tid:
                        continue
                    new_managed.add(tid)
                    new_policies[tid] = TenantQuotaPolicy(
                        rpm=max(1, int(r.get("rpm") or 120)),
                        burst=max(1, int(r.get("burst") or 30)),
                        max_concurrent=max(1, int(r.get("max_concurrent") or 16)),
                        tpm=max(0, int(r.get("tpm") or 0)),
                    )
                with self._lock:
                    for tid, pol in new_policies.items():
                        if self._manual_policy_seq.get(tid, 0) > start_seq:
                            continue
                        self._policies[tid] = pol
                        st = self._states.get(tid)
                        if st is not None:
                            st.tokens = min(float(pol.burst), st.tokens)
                    for stale_tid in self._managed_tenants - new_managed:
                        if self._manual_policy_seq.get(stale_tid, 0) > start_seq:
                            continue
                        self._policies.pop(stale_tid, None)
                    self._managed_tenants = {
                        tid for tid in new_managed
                        if self._manual_policy_seq.get(tid, 0) <= start_seq
                    }
                    self._quota_version = ver
                    self._quota_file_sig = file_sig
                    self._quota_store_id = store_id
                    self._quota_checked_at = time.monotonic()
                return len(new_managed)
            except Exception:
                self._quota_checked_at = time.monotonic()
                return 0

    def _resolve_bucket_key(self, tenant_id: str) -> str:
        if tenant_id in self._policies:
            return tenant_id
        for prefix in ("ws:", "org:"):
            if tenant_id.startswith(prefix):
                stripped = tenant_id[len(prefix) :]
                if stripped and (stripped in self._policies or stripped in self._states):
                    return stripped
        return tenant_id

    def _policy_for(self, tenant_id: str) -> TenantQuotaPolicy:
        resolved = self._resolve_bucket_key(tenant_id)
        return self._policies.get(resolved, self._default_policy)

    def _evict_idle_if_needed(self) -> None:
        if len(self._states) < self._max_tenants:
            return
        idle_candidates = [
            (state.last_seen, tid)
            for tid, state in self._states.items()
            if state.inflight <= 0
        ]
        if not idle_candidates:
            return
        idle_candidates.sort()
        to_remove = len(self._states) - self._max_tenants + 1
        for _seen, tid in idle_candidates[:to_remove]:
            self._states.pop(tid, None)

    def _state_for(self, tenant_id: str, policy: TenantQuotaPolicy, now: float) -> _TenantBucketState:
        state = self._states.get(tenant_id)
        if state is None:
            self._evict_idle_if_needed()
            state = _TenantBucketState(tokens=float(policy.burst), last_refill=now, last_seen=now)
            self._states[tenant_id] = state
            return state
        elapsed = max(0.0, now - state.last_refill)
        if elapsed > 0 and policy.rpm > 0:
            refill = elapsed * (policy.rpm / 60.0)
            state.tokens = state.tokens + refill
            state.last_refill = now
        state.tokens = min(float(policy.burst), state.tokens)
        state.last_seen = now
        return state

    def acquire(self, tenant_id: str = "default") -> RateLimitResult:
        """Consume one request token and reserve one concurrent in-flight slot."""
        self._maybe_sync_quotas(force=False)
        now = self._clock()
        with self._lock:
            policy = self._policy_for(tenant_id)
            bucket_id = self._resolve_bucket_key(tenant_id)
            state = self._state_for(bucket_id, policy, now)
            local_inflight_snap = state.inflight
            adapter = self._counter_adapter

        acquired_slot_owner: str | None = None
        if adapter is not None and policy.max_concurrent > 0:
            acquire_slot_fn = getattr(adapter, "acquire_rate_slot", None)
            if callable(acquire_slot_fn):
                cand_owner = f"{self._worker_tag}:{uuid.uuid4().hex[:10]}"
                slot_ok, _cur = acquire_slot_fn(
                    f"rl:slot:{bucket_id}",
                    max_concurrent=policy.max_concurrent,
                    owner=cand_owner,
                    ttl_s=120.0,
                )
                if not slot_ok:
                    with self._lock:
                        cur_state = self._states.get(bucket_id)
                        toks = int(cur_state.tokens) if cur_state is not None else policy.burst
                    return RateLimitResult(
                        allowed=False,
                        remaining=toks,
                        limit=policy.rpm,
                        reset_after_s=1.0,
                        retry_after_s=1.0,
                        reason="concurrency_limit",
                    )
                acquired_slot_owner = cand_owner
            else:
                eff_inflight = self._cluster_inflight_count(bucket_id, local_inflight_snap)
                if eff_inflight >= policy.max_concurrent:
                    with self._lock:
                        cur_state = self._states.get(bucket_id)
                        toks = int(cur_state.tokens) if cur_state is not None else policy.burst
                    return RateLimitResult(
                        allowed=False,
                        remaining=toks,
                        limit=policy.rpm,
                        reset_after_s=1.0,
                        retry_after_s=1.0,
                        reason="concurrency_limit",
                    )

        def _release_preacquired_slot() -> None:
            if acquired_slot_owner is not None and adapter is not None:
                rel_fn = getattr(adapter, "release_rate_slot", None)
                if callable(rel_fn):
                    try:
                        rel_fn(f"rl:slot:{bucket_id}", owner=acquired_slot_owner)
                    except Exception:
                        _log.debug("cluster rate slot rollback failed for %s", bucket_id, exc_info=True)

        sync_inflight: int | None = None
        with self._lock:
            policy = self._policy_for(tenant_id)
            bucket_id = self._resolve_bucket_key(tenant_id)
            state = self._state_for(bucket_id, policy, now)
            if policy.tpm > 0:
                cutoff = now - 60.0
                while state.token_events and state.token_events[0][0] <= cutoff:
                    state.token_events.popleft()
                used_tokens = (
                    int(self._counter_adapter.get_window(f"tpm:{bucket_id}", window_s=60.0))
                    if self._counter_adapter is not None
                    else sum(cnt for _ts, cnt in state.token_events)
                )
                if used_tokens >= policy.tpm:
                    _release_preacquired_slot()
                    retry_fn = (
                        getattr(self._counter_adapter, "window_retry_after", None)
                        if self._counter_adapter is not None
                        else None
                    )
                    if callable(retry_fn):
                        wait_s = max(1.0, float(retry_fn(f"tpm:{bucket_id}", window_s=60.0)))
                    else:
                        oldest_ts = state.token_events[0][0] if state.token_events else now
                        wait_s = max(1.0, (oldest_ts + 60.0) - now)
                    return RateLimitResult(
                        allowed=False,
                        remaining=0,
                        limit=policy.tpm,
                        reset_after_s=wait_s,
                        retry_after_s=wait_s,
                        reason="tpm_exceeded",
                    )
            if policy.max_concurrent > 0 and self._counter_adapter is None:
                if state.inflight >= policy.max_concurrent:
                    return RateLimitResult(
                        allowed=False,
                        remaining=int(state.tokens),
                        limit=policy.rpm,
                        reset_after_s=1.0,
                        retry_after_s=1.0,
                        reason="concurrency_limit",
                    )
            if policy.rpm > 0:
                if self._counter_adapter is not None:
                    tb_fn = getattr(self._counter_adapter, "check_token_bucket", None)
                    if callable(tb_fn):
                        allowed_tb, rem_tb, retry_tb = tb_fn(
                            f"rl:rpm:{bucket_id}",
                            cost=1.0,
                            capacity=float(policy.burst),
                            refill_per_s=policy.rpm / 60.0,
                        )
                        if not allowed_tb:
                            _release_preacquired_slot()
                            return RateLimitResult(
                                allowed=False,
                                remaining=0,
                                limit=policy.rpm,
                                reset_after_s=retry_tb,
                                retry_after_s=retry_tb,
                                reason="rpm_exceeded",
                            )
                        rem = max(0, int(rem_tb))
                        # The bucket decides admission; the window counts admitted
                        # requests, which snapshot() reports as rpm_used.
                        self._counter_adapter.incr_window(f"rl:rpm:{bucket_id}", 1, window_s=60.0)
                    else:
                        new_rpm = int(self._counter_adapter.incr_window(f"rl:rpm:{bucket_id}", 1, window_s=60.0))
                        if new_rpm > policy.rpm:
                            _release_preacquired_slot()
                            return RateLimitResult(
                                allowed=False,
                                remaining=0,
                                limit=policy.rpm,
                                reset_after_s=60.0,
                                retry_after_s=1.0,
                                reason="rpm_exceeded",
                            )
                        rem = max(0, policy.rpm - new_rpm)
                else:
                    if state.tokens < 1.0:
                        rate = policy.rpm / 60.0
                        retry_s = (1.0 - state.tokens) / rate if rate > 0 else 60.0
                        return RateLimitResult(
                            allowed=False,
                            remaining=0,
                            limit=policy.rpm,
                            reset_after_s=retry_s,
                            retry_after_s=retry_s,
                            reason="rpm_exceeded",
                        )
                    state.tokens -= 1.0
                    rem = int(state.tokens)
            else:
                rem = int(state.tokens)
            state.inflight += 1
            if acquired_slot_owner is not None:
                self._slot_owners.setdefault(bucket_id, deque()).append(acquired_slot_owner)
            elif self._counter_adapter is not None and policy.max_concurrent > 0:
                sync_inflight = state.inflight
            rate = policy.rpm / 60.0 if policy.rpm > 0 else 1.0
            missing = max(0.0, policy.burst - state.tokens)
            result = RateLimitResult(
                allowed=True,
                remaining=rem,
                limit=policy.rpm,
                reset_after_s=missing / rate if rate > 0 else 0.0,
                retry_after_s=0.0,
            )
        if sync_inflight is not None:
            self._sync_worker_inflight(bucket_id, sync_inflight)
        return result

    def release(self, tenant_id: str = "default") -> None:
        sync_bucket: str | None = None
        sync_val = 0
        slot_owner: str | None = None
        slot_bucket: str | None = None
        adapter: Any = None
        with self._lock:
            bucket_id = self._resolve_bucket_key(tenant_id)
            owners_q = self._slot_owners.get(bucket_id)
            if owners_q:
                slot_owner = owners_q.popleft()
                slot_bucket = bucket_id
                adapter = self._counter_adapter
            state = self._states.get(bucket_id)
            if state is not None and state.inflight > 0:
                state.inflight -= 1
                if slot_owner is None and self._counter_adapter is not None:
                    sync_bucket = bucket_id
                    sync_val = state.inflight
        if slot_owner is not None and slot_bucket is not None and adapter is not None:
            rel_fn = getattr(adapter, "release_rate_slot", None)
            if callable(rel_fn):
                try:
                    rel_fn(f"rl:slot:{slot_bucket}", owner=slot_owner)
                except Exception:
                    _log.debug("cluster rate slot release failed for %s", slot_bucket, exc_info=True)
        if sync_bucket is not None:
            self._sync_worker_inflight(sync_bucket, sync_val)

    @contextmanager
    def guard(self, tenant_id: str = "default") -> Iterator[RateLimitResult]:
        res = self.acquire(tenant_id)
        try:
            yield res
        finally:
            if res.allowed:
                self.release(tenant_id)

    def consume_tokens(self, tenant_id: str, tokens: int, *, force_record: bool = False) -> RateLimitResult:
        """Charge ``tokens`` against the rolling 60-second TPM quota when configured."""
        self._maybe_sync_quotas(force=False)
        charge = max(0, int(tokens))
        now = self._clock()
        with self._lock:
            policy = self._policy_for(tenant_id)
            if policy.tpm <= 0:
                return RateLimitResult(
                    allowed=True, remaining=0, limit=0, reset_after_s=0.0, retry_after_s=0.0,
                )
            bucket_id = self._resolve_bucket_key(tenant_id)
            state = self._state_for(bucket_id, policy, now)
            cutoff = now - 60.0
            while state.token_events and state.token_events[0][0] <= cutoff:
                state.token_events.popleft()
            used = (
                self._counter_adapter.get_window(f"tpm:{bucket_id}", window_s=60.0)
                if self._counter_adapter is not None
                else sum(cnt for _ts, cnt in state.token_events)
            )
            if charge > policy.tpm:
                if force_record and charge > 0:
                    state.token_events.append((now, charge))
                    if self._counter_adapter is not None:
                        self._counter_adapter.incr_window(f"tpm:{bucket_id}", charge, window_s=60.0)
                return RateLimitResult(
                    allowed=False,
                    remaining=max(0, policy.tpm - (used + (charge if force_record else 0))),
                    limit=policy.tpm,
                    reset_after_s=0.0,
                    retry_after_s=0.0,
                    reason="charge_exceeds_tpm_limit",
                )
            if used + charge > policy.tpm:
                if force_record and charge > 0:
                    state.token_events.append((now, charge))
                    if self._counter_adapter is not None:
                        self._counter_adapter.incr_window(f"tpm:{bucket_id}", charge, window_s=60.0)
                retry_fn = (
                    getattr(self._counter_adapter, "window_retry_after", None)
                    if self._counter_adapter is not None
                    else None
                )
                if callable(retry_fn):
                    wait_s = max(1.0, float(retry_fn(f"tpm:{bucket_id}", window_s=60.0)))
                else:
                    oldest_ts = state.token_events[0][0] if state.token_events else now
                    wait_s = max(1.0, (oldest_ts + 60.0) - now)
                return RateLimitResult(
                    allowed=False,
                    remaining=max(0, policy.tpm - (used + (charge if force_record else 0))),
                    limit=policy.tpm,
                    reset_after_s=wait_s,
                    retry_after_s=wait_s,
                    reason="tpm_exceeded",
                )
            if charge > 0:
                state.token_events.append((now, charge))
                if self._counter_adapter is not None:
                    self._counter_adapter.incr_window(f"tpm:{bucket_id}", charge, window_s=60.0)
            return RateLimitResult(
                allowed=True,
                remaining=max(0, policy.tpm - (used + charge)),
                limit=policy.tpm,
                reset_after_s=60.0,
                retry_after_s=0.0,
            )

    def reserve_tpm_budget(self, tenant_id: str, estimated_tokens: int) -> RateLimitResult:
        """Atomically pre-reserve ``estimated_tokens`` from rolling TPM quota across workers."""
        self._maybe_sync_quotas(force=False)
        est = max(0, int(estimated_tokens))
        now = self._clock()
        with self._lock:
            policy = self._policy_for(tenant_id)
            if policy.tpm <= 0:
                return RateLimitResult(
                    allowed=True, remaining=0, limit=0, reset_after_s=0.0, retry_after_s=0.0,
                )
            if est > policy.tpm:
                return RateLimitResult(
                    allowed=False,
                    remaining=0,
                    limit=policy.tpm,
                    reset_after_s=0.0,
                    retry_after_s=0.0,
                    reason="charge_exceeds_tpm_limit",
                )
            bucket_id = self._resolve_bucket_key(tenant_id)
            if self._counter_adapter is not None and hasattr(self._counter_adapter, "reserve_budget_slot"):
                allowed, rem, retry_s = self._counter_adapter.reserve_budget_slot(
                    f"tpm:{bucket_id}",
                    amount=est,
                    limit=policy.tpm,
                    window_s=60.0,
                )
                return RateLimitResult(
                    allowed=bool(allowed),
                    remaining=int(rem),
                    limit=policy.tpm,
                    reset_after_s=retry_s if not allowed else 60.0,
                    retry_after_s=retry_s if not allowed else 0.0,
                    reason="" if allowed else "tpm_exceeded",
                )
            return self.consume_tokens(tenant_id, est, force_record=False)

    def settle_tpm_budget(self, tenant_id: str, reserved_tokens: int, actual_tokens: int) -> int:
        """Reconcile a prior ``reserve_tpm_budget`` reservation with actual billed tokens."""
        self._maybe_sync_quotas(force=False)
        res_toks = max(0, int(reserved_tokens))
        act_toks = max(0, int(actual_tokens))
        delta = act_toks - res_toks
        now = self._clock()
        with self._lock:
            policy = self._policy_for(tenant_id)
            bucket_id = self._resolve_bucket_key(tenant_id)
            if self._counter_adapter is not None and hasattr(self._counter_adapter, "settle_budget_slot"):
                return int(
                    self._counter_adapter.settle_budget_slot(
                        f"tpm:{bucket_id}",
                        reserved=res_toks,
                        actual=act_toks,
                        window_s=60.0,
                    )
                )
            state = self._state_for(bucket_id, policy, now)
            cutoff = now - 60.0
            while state.token_events and state.token_events[0][0] <= cutoff:
                state.token_events.popleft()
            if delta > 0:
                state.token_events.append((now, delta))
            elif delta < 0:
                to_refund = -delta
                while state.token_events and to_refund > 0:
                    ts, cnt = state.token_events[-1]
                    if cnt <= to_refund:
                        state.token_events.pop()
                        to_refund -= cnt
                    else:
                        state.token_events[-1] = (ts, max(0, cnt - to_refund))
                        to_refund = 0
            return max(0, sum(cnt for _ts, cnt in state.token_events))

    def snapshot(self, tenant_id: str = "default") -> dict[str, Any]:
        self._maybe_sync_quotas(force=False)
        now = self._clock()
        with self._lock:
            policy = self._policy_for(tenant_id)
            bucket_id = self._resolve_bucket_key(tenant_id)
            state = self._state_for(bucket_id, policy, now)
            cutoff = now - 60.0
            while state.token_events and state.token_events[0][0] <= cutoff:
                state.token_events.popleft()
            used_tokens = (
                int(self._counter_adapter.get_window(f"tpm:{bucket_id}", window_s=60.0))
                if self._counter_adapter is not None
                else sum(cnt for _ts, cnt in state.token_events)
            )
            shared_rpm = (
                int(self._counter_adapter.get_window(f"rl:rpm:{bucket_id}", window_s=60.0))
                if self._counter_adapter is not None and policy.rpm > 0
                else None
            )
            return {
                "tenant_id": tenant_id,
                "remaining_burst": max(0, policy.rpm - shared_rpm) if shared_rpm is not None else int(state.tokens),
                "inflight": state.inflight,
                "tpm_used": used_tokens,
                "rpm_used": shared_rpm,
                "policy": {
                    "rpm": policy.rpm,
                    "burst": policy.burst,
                    "max_concurrent": policy.max_concurrent,
                    "tpm": policy.tpm,
                },
            }


def _extract_tenant(scope: dict[str, Any], *, trust_tenant_header: bool = False) -> str:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    state = scope.get("state")
    if isinstance(state, dict):
        authority = state.get("authority")
        if isinstance(authority, dict):
            if authority.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
                ws = authority.get("workspace_id")
                if isinstance(ws, str) and ws:
                    return f"ws:{ws}"
            pid = authority.get("principal_id")
            if isinstance(pid, str) and pid:
                return pid
    if trust_tenant_header:
        headers = dict(scope.get("headers") or ())
        hdr = headers.get(b"x-tenant-id")
        if isinstance(hdr, bytes) and hdr:
            decoded = hdr.decode("latin-1", errors="ignore").strip()
            if decoded:
                return decoded
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        return str(client[0])
    return "default"


class RateLimitMiddleware:
    """Lightweight ASGI middleware enforcing :class:`TenantRateLimiter` on HTTP & WebSocket scopes."""

    def __init__(
        self,
        app: Any,
        limiter: TenantRateLimiter,
        *,
        exempt_paths: tuple[str, ...] = ("/healthz", "/readyz", "/healthz/live", "/healthz/ready"),
        trust_tenant_header: bool = False,
    ) -> None:
        self.app = app
        self.limiter = limiter
        self.exempt_paths = frozenset(exempt_paths)
        self.trust_tenant_header = bool(trust_tenant_header)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"} or scope.get("path") in self.exempt_paths:
            await self.app(scope, receive, send)
            return

        tenant = _extract_tenant(scope, trust_tenant_header=self.trust_tenant_header)
        if getattr(self.limiter, "_counter_adapter", None) is not None:
            import asyncio

            verdict = await asyncio.to_thread(self.limiter.acquire, tenant)
        else:
            if getattr(self.limiter, "_quota_checked_at", 0.0) == 0.0:
                import asyncio

                await asyncio.to_thread(self.limiter.sync_from_quota_store, force=False)
            else:
                schedule = getattr(self.limiter, "_maybe_schedule_quota_sync", None)
                if callable(schedule):
                    schedule()
            verdict = self.limiter.acquire(tenant)
        if not verdict.allowed:
            if scope_type == "websocket":
                await send({
                    "type": "websocket.close",
                    "code": 1008,
                    "reason": verdict.reason or "rate_limited",
                })
                return
            body = json.dumps({
                "error": "rate_limited",
                "reason": verdict.reason or "rate_limited",
                "retry_after_s": round(verdict.retry_after_s, 3),
            }).encode("utf-8")
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                *[(k.lower().encode("ascii"), v.encode("ascii")) for k, v in verdict.headers().items()],
            ]
            await send({"type": "http.response.start", "status": 429, "headers": headers})
            await send({"type": "http.response.body", "body": body})
            return

        if scope_type == "websocket":
            try:
                await self.app(scope, receive, send)
            finally:
                if getattr(self.limiter, "_counter_adapter", None) is not None:
                    import asyncio

                    await asyncio.to_thread(self.limiter.release, tenant)
                else:
                    self.limiter.release(tenant)
            return

        extra_headers = [
            (k.lower().encode("ascii"), v.encode("ascii"))
            for k, v in verdict.headers().items()
        ]

        async def _send_with_headers(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                raw_hdrs = list(message.get("headers") or ())
                raw_hdrs.extend(extra_headers)
                message = {**message, "headers": raw_hdrs}
            await send(message)

        try:
            await self.app(scope, receive, _send_with_headers)
        finally:
            if getattr(self.limiter, "_counter_adapter", None) is not None:
                import asyncio

                await asyncio.to_thread(self.limiter.release, tenant)
            else:
                self.limiter.release(tenant)


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def trust_tenant_header_from_env() -> bool:
    """Return True only when ``OPENPROGRAM_TRUST_TENANT_HEADER`` opts in explicitly."""
    return os.environ.get("OPENPROGRAM_TRUST_TENANT_HEADER", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _shared_limiters_enabled() -> bool:
    for env_var in ("OPENPROGRAM_SHARED_LIMITERS", "OPENPROGRAM_MULTI_WORKER"):
        if os.environ.get(env_var, "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return os.environ.get("OPENPROGRAM_STATE_BACKEND", "").strip().lower() in {"redis", "postgres"}


def rate_limiter_from_env() -> TenantRateLimiter:
    """Construct a :class:`TenantRateLimiter` parameterized from server env variables."""
    policy = TenantQuotaPolicy(
        rpm=_env_int("OPENPROGRAM_RATE_LIMIT_RPM", 6000, minimum=1),
        burst=_env_int("OPENPROGRAM_RATE_LIMIT_BURST", 500, minimum=1),
        max_concurrent=_env_int("OPENPROGRAM_RATE_LIMIT_MAX_CONCURRENT", 256, minimum=1),
        tpm=_env_int("OPENPROGRAM_RATE_LIMIT_TPM", 0, minimum=0),
    )
    adapter = None
    if _shared_limiters_enabled():
        from openprogram.state.backend_adapter import get_state_backend_adapter

        adapter = get_state_backend_adapter()
    return TenantRateLimiter(default_policy=policy, counter_adapter=adapter)


_DEFAULT_LIMITER_LOCK = threading.Lock()
_DEFAULT_LIMITER: TenantRateLimiter | None = None


def get_default_rate_limiter() -> TenantRateLimiter:
    """Return the process-wide HTTP/WebSocket tenant rate limiter."""
    global _DEFAULT_LIMITER
    with _DEFAULT_LIMITER_LOCK:
        if _DEFAULT_LIMITER is None:
            _DEFAULT_LIMITER = rate_limiter_from_env()
        return _DEFAULT_LIMITER


def reset_default_rate_limiter() -> None:
    """Clear the cached process-wide rate limiter (useful when env vars change in tests)."""
    global _DEFAULT_LIMITER
    with _DEFAULT_LIMITER_LOCK:
        _DEFAULT_LIMITER = None


def forward_usage_to_default_limiter(usage: Any) -> None:
    """Forward usage-ledger token totals into the active process rate limiter."""
    limiter = _DEFAULT_LIMITER
    if limiter is None or usage is None:
        return

    def _safe_int(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            return 0
        return max(0, value)

    explicit_total = _safe_int(getattr(usage, "total_tokens", 0))
    subtotal = (
        _safe_int(getattr(usage, "input_tokens", 0))
        + _safe_int(getattr(usage, "output_tokens", 0))
        + _safe_int(getattr(usage, "cache_read_tokens", 0))
        + _safe_int(getattr(usage, "cache_write_tokens", 0))
    )
    total = max(explicit_total, subtotal)
    if total <= 0:
        return
    tenant_raw = getattr(usage, "tenant_id", None) or getattr(usage, "principal_id", None)
    if not tenant_raw:
        try:
            from openprogram.models.usage.context import current_usage_context

            ctx = current_usage_context()
            tenant_raw = getattr(ctx, "tenant_id", None) or getattr(ctx, "principal_id", None)
        except Exception:
            tenant_raw = None
    tenant = str(tenant_raw or "default")
    limiter.consume_tokens(tenant, total, force_record=True)


__all__ = [
    "RateLimitMiddleware",
    "RateLimitResult",
    "TenantQuotaPolicy",
    "TenantRateLimiter",
    "forward_usage_to_default_limiter",
    "get_default_rate_limiter",
    "rate_limiter_from_env",
    "reset_default_rate_limiter",
    "trust_tenant_header_from_env",
]
