"""Per-provider/model circuit breaker for fast failover across degraded upstreams."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Literal

BreakerState = Literal["closed", "open", "half_open"]


@dataclass
class _Entry:
    state: BreakerState = "closed"
    consecutive_failures: int = 0
    open_trips: int = 0
    opened_until: float = 0.0
    probe_in_flight: bool = False


class ProviderCircuitBreaker:
    """Thread-safe ``(provider, model)`` circuit breaker with exponential cooldown."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        base_cooldown_s: float = 15.0,
        max_cooldown_s: float = 60.0,
        clock=time.monotonic,
    ) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._base_cooldown_s = float(base_cooldown_s)
        self._max_cooldown_s = float(max_cooldown_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], _Entry] = {}

    @staticmethod
    def _key(provider: str, model: str) -> tuple[str, str]:
        return (str(provider or ""), str(model or ""))

    def is_available(self, provider: str, model: str) -> bool:
        """Non-mutating readiness check for ordering failover candidates."""
        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.state == "closed":
                return True
            if entry.state == "open":
                return now >= entry.opened_until
            return not entry.probe_in_flight

    def allow_request(self, provider: str, model: str) -> bool:
        """Reserve an attempt slot, transitioning expired ``open`` entries to ``half_open``."""
        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.state == "closed":
                return True
            if entry.state == "open":
                if now < entry.opened_until:
                    return False
                entry.state = "half_open"
                entry.probe_in_flight = True
                return True
            if not entry.probe_in_flight:
                entry.probe_in_flight = True
                return True
            return False

    def release_probe(self, provider: str, model: str) -> None:
        key = self._key(provider, model)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.probe_in_flight:
                entry.probe_in_flight = False

    def record_success(self, provider: str, model: str) -> None:
        key = self._key(provider, model)
        with self._lock:
            self._entries.pop(key, None)

    def record_failure(self, provider: str, model: str) -> BreakerState:
        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry()
                self._entries[key] = entry
            entry.consecutive_failures += 1
            if entry.state == "half_open" or entry.consecutive_failures >= self._failure_threshold:
                cooldown = min(
                    self._max_cooldown_s,
                    self._base_cooldown_s * (2 ** min(entry.open_trips, 6)),
                )
                entry.state = "open"
                entry.open_trips += 1
                entry.opened_until = now + cooldown
                entry.probe_in_flight = False
            return entry.state

    def state_of(self, provider: str, model: str) -> BreakerState:
        key = self._key(provider, model)
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return "closed"
            if entry.state == "open" and now >= entry.opened_until:
                return "half_open"
            return entry.state

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()


_DEFAULT_BREAKER = ProviderCircuitBreaker()


def get_circuit_breaker() -> ProviderCircuitBreaker:
    return _DEFAULT_BREAKER
