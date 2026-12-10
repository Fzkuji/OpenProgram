"""Reactive hot config reloader notifying live subsystems on config mutations."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Any, Callable

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReloadReport:
    reloaded_at: float
    changed_keys: tuple[str, ...]
    hooks_applied: tuple[str, ...]
    errors: tuple[str, ...]


ReloadHook = Callable[[dict[str, Any], tuple[str, ...]], None]


def _diff_keys(old: dict[str, Any], new: dict[str, Any], prefix: str = "") -> list[str]:
    changed: list[str] = []
    keys = set(old.keys()) | set(new.keys())
    for k in sorted(keys):
        full = f"{prefix}.{k}" if prefix else str(k)
        ov, nv = old.get(k), new.get(k)
        if ov == nv:
            continue
        if isinstance(ov, dict) and isinstance(nv, dict):
            changed.extend(_diff_keys(ov, nv, prefix=full))
        else:
            changed.append(full)
    return changed


class ConfigReloader:
    """Computes live configuration diffs and fans updates out to registered runtime hooks."""

    def __init__(self, *, reader: Callable[[], dict[str, Any]] | None = None) -> None:
        self._reader = reader
        self._lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self._last_config: dict[str, Any] = {}
        self._hooks: dict[str, ReloadHook] = {}
        self._watcher_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None

    def register_hook(self, name: str, fn: ReloadHook) -> None:
        with self._lock:
            self._hooks[str(name)] = fn

    def unregister_hook(self, name: str) -> bool:
        with self._lock:
            return self._hooks.pop(str(name), None) is not None

    def watcher_running(self) -> bool:
        with self._lock:
            return bool(self._watcher_thread is not None and self._watcher_thread.is_alive())

    def start_watcher(self, *, interval_s: float = 5.0) -> threading.Thread:
        """Start idempotent daemon polling thread that triggers ``reload()`` on interval."""
        poll_interval = max(0.02, float(interval_s))
        with self._lock:
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return self._watcher_thread
            self._watcher_stop.clear()

            def _loop() -> None:
                while not self._watcher_stop.wait(poll_interval):
                    try:
                        self.reload()
                    except Exception:  # noqa: BLE001
                        _log.debug("config reloader watcher tick failed", exc_info=True)

            thread = threading.Thread(
                target=_loop,
                daemon=True,
                name="openprogram-config-reloader",
            )
            thread.start()
            self._watcher_thread = thread
            return thread

    def stop_watcher(self, *, timeout_s: float = 1.0) -> None:
        """Signal the watcher thread to stop and wait up to ``timeout_s``."""
        with self._lock:
            self._watcher_stop.set()
            thread = self._watcher_thread
            self._watcher_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.05, float(timeout_s)))

    def reload(self, *, override_config: dict[str, Any] | None = None) -> ReloadReport:
        with self._reload_lock:
            if override_config is not None:
                new_cfg = copy.deepcopy(override_config)
            elif self._reader is not None:
                new_cfg = copy.deepcopy(dict(self._reader() or {}))
            else:
                from openprogram.state.config import read_config

                new_cfg = copy.deepcopy(dict(read_config() or {}))
            with self._lock:
                changed = tuple(_diff_keys(self._last_config, new_cfg))
                hooks = list(self._hooks.items())
            applied: list[str] = []
            errors: list[str] = []
            for name, fn in hooks:
                try:
                    fn(copy.deepcopy(new_cfg), changed)
                    applied.append(name)
                except Exception as exc:
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
            if not errors:
                with self._lock:
                    self._last_config = new_cfg
            return ReloadReport(
                reloaded_at=time.time(),
                changed_keys=changed,
                hooks_applied=tuple(applied),
                errors=tuple(errors),
            )


def _apply_spend_caps(cfg: dict[str, Any], _changed: tuple[str, ...]) -> None:
    from openprogram.models.providers.streaming.budget import get_spend_circuit_breaker

    spend = cfg.get("spend")
    if spend is None:
        if "spend" in _changed:
            get_spend_circuit_breaker().set_caps(
                global_cap_usd=None,
                tenant_cap_usd=None,
                session_cap_usd=None,
                window_seconds=None,
            )
        return
    if not isinstance(spend, dict):
        raise ValueError("spend config must be an object")
    get_spend_circuit_breaker().set_caps(
        global_cap_usd=spend.get("global_cap_usd"),
        tenant_cap_usd=spend.get("tenant_cap_usd"),
        session_cap_usd=spend.get("session_cap_usd"),
        window_seconds=spend.get("window_seconds"),
    )


def _apply_rate_limit(cfg: dict[str, Any], _changed: tuple[str, ...]) -> None:
    rl = cfg.get("rate_limit")
    if rl is None:
        return
    if not isinstance(rl, dict):
        raise ValueError("rate_limit config must be an object")
    for field_name, default_val, min_val in (
        ("rpm", 6000, 1),
        ("burst", 500, 1),
        ("max_concurrent", 256, 1),
        ("tpm", 0, 0),
    ):
        raw = rl.get(field_name, default_val)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < min_val:
            raise ValueError(f"rate_limit.{field_name} must be an integer >= {min_val}")


def install_default_reload_hooks(reloader: ConfigReloader) -> None:
    reloader.register_hook("spend_circuit_breaker", _apply_spend_caps)
    reloader.register_hook("rate_limit_validation", _apply_rate_limit)


_RELOADER_LOCK = threading.Lock()
_DEFAULT_RELOADER: ConfigReloader | None = None


def get_config_reloader() -> ConfigReloader:
    global _DEFAULT_RELOADER
    with _RELOADER_LOCK:
        if _DEFAULT_RELOADER is None:
            reloader = ConfigReloader()
            install_default_reload_hooks(reloader)
            _DEFAULT_RELOADER = reloader
        return _DEFAULT_RELOADER


def reset_config_reloader() -> None:
    global _DEFAULT_RELOADER
    with _RELOADER_LOCK:
        reloader = _DEFAULT_RELOADER
        _DEFAULT_RELOADER = None
    if reloader is not None:
        reloader.stop_watcher(timeout_s=0.5)


__all__ = [
    "ConfigReloader",
    "ReloadHook",
    "ReloadReport",
    "get_config_reloader",
    "install_default_reload_hooks",
    "reset_config_reloader",
]
