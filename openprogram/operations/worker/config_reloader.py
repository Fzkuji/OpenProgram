"""Reactive hot config reloader notifying live subsystems on config mutations."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Any, Callable

from openprogram.host._platform import changes

_log = logging.getLogger(__name__)

#: A look at the file even when nothing announced a change of it.
_RESYNC_SECONDS = 300.0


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
    """Computes live configuration diffs and fans updates out to registered runtime hooks.

    ``reload`` reads the configuration and calls every hook. ``check`` is for
    the watcher: while the file is the one every hook has taken, a look is
    one ``stat``. The watcher looks when this process wrote the configuration
    or the file changed on the disk; after a hook failed, and with a reader
    of its own, nothing announces when to try again, so it looks every
    ``interval_s``.
    """

    def __init__(self, *, reader: Callable[[], dict[str, Any]] | None = None) -> None:
        self._reader = reader
        self._lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self._last_config: dict[str, Any] = {}
        self._hooks: dict[str, ReloadHook] = {}
        self._hooks_registered = 0
        #: The file every hook has taken without an error, and how many had registered by then.
        self._taken: tuple[tuple, int] | None = None
        self._watcher_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self._changed: changes.Listener | None = None

    def register_hook(self, name: str, fn: ReloadHook) -> None:
        with self._lock:
            self._hooks[str(name)] = fn
            self._hooks_registered += 1
            if self._changed is not None:
                self._changed.wake()  # A new hook takes the configuration as it is.

    def unregister_hook(self, name: str) -> bool:
        with self._lock:
            return self._hooks.pop(str(name), None) is not None

    def watcher_running(self) -> bool:
        with self._lock:
            return bool(self._watcher_thread is not None and self._watcher_thread.is_alive())

    def start_watcher(self, *, interval_s: float = 5.0) -> threading.Thread:
        """Start the daemon thread that calls ``check()`` when the configuration changed; once."""
        poll_interval = max(0.02, float(interval_s))
        with self._lock:
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return self._watcher_thread
            self._watcher_stop.clear()
            from openprogram.state.paths import get_config_path
            from openprogram.state.user.config import CONFIG_TOPIC

            changed = self._changed = changes.listen(CONFIG_TOPIC)
            if self._reader is None:
                changes.watch(get_config_path().parent, CONFIG_TOPIC, names={get_config_path().name})

            def _loop() -> None:
                while not self._watcher_stop.is_set():
                    settled = self._taken is not None
                    changes.wait_for(changed, resync=_RESYNC_SECONDS if settled else poll_interval, poll=poll_interval)
                    if self._watcher_stop.is_set():
                        return
                    try:
                        self.check()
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
            if self._changed is not None:
                self._changed.close()
            thread = self._watcher_thread
            self._watcher_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.05, float(timeout_s)))

    def check(self) -> ReloadReport | None:
        """Reload if the file changed, a hook is new, or the last reload left an error; else ``None``."""
        taken = self._taken
        if taken is not None and taken == (self._file(), self._hooks_registered):
            return None
        return self.reload()

    def _file(self) -> tuple | None:
        """The identity of the file, or ``None`` when it does not tell whether the configuration changed."""
        if self._reader is not None:
            return None
        from openprogram.state.user.config import config_identity

        return config_identity()

    def reload(self, *, override_config: dict[str, Any] | None = None) -> ReloadReport:
        with self._reload_lock:
            # Looked at before it is read: a write in between shows at the next look.
            file = self._file() if override_config is None else None
            if override_config is not None:
                new_cfg = copy.deepcopy(override_config)
            elif self._reader is not None:
                new_cfg = copy.deepcopy(dict(self._reader() or {}))
            else:
                from openprogram.state.user.config import read_config

                new_cfg = read_config()
            with self._lock:
                # Neither is ever changed: a hook gets a copy of its own.
                prev_snapshot = self._last_config
                hooks = list(self._hooks.items())
                registered = self._hooks_registered
            changed = tuple(_diff_keys(prev_snapshot, new_cfg))
            applied: list[str] = []
            errors: list[str] = []
            failed_sections: set[str] = set()
            for name, fn in hooks:
                try:
                    fn(copy.deepcopy(new_cfg), changed)
                    applied.append(name)
                except Exception as exc:
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
                    failed_sections.add(name)
            # Update last_config even on partial hook failure so valid sections don't re-fire every 5s.
            if not errors:
                with self._lock:
                    self._last_config = new_cfg
            elif len(applied) > 0:
                updated_cfg = dict(new_cfg)
                if "spend_circuit_breaker" in failed_sections:
                    if "spend" in prev_snapshot:
                        updated_cfg["spend"] = prev_snapshot["spend"]
                    else:
                        updated_cfg.pop("spend", None)
                if "rate_limit_validation" in failed_sections:
                    if "rate_limit" in prev_snapshot:
                        updated_cfg["rate_limit"] = prev_snapshot["rate_limit"]
                    else:
                        updated_cfg.pop("rate_limit", None)
                with self._lock:
                    self._last_config = updated_cfg
            self._taken = (file, registered) if file is not None and not errors else None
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


def _section_changed(changed: tuple[str, ...], section: str) -> bool:
    if not changed:
        return False
    prefix = f"{section}."
    return any(k == section or k.startswith(prefix) for k in changed)


def _apply_dlp_policy(_cfg: dict[str, Any], changed: tuple[str, ...]) -> None:
    if not (_section_changed(changed, "dlp") or _section_changed(changed, "security")):
        return
    from openprogram.state.safeguards import dlp as dlp_mod

    inst = getattr(dlp_mod, "_DEFAULT_DLP_ENGINE", None)
    if inst is not None:
        inst.reload()


def _apply_hooks_registry(cfg: dict[str, Any], changed: tuple[str, ...]) -> None:
    if not _section_changed(changed, "hooks"):
        return
    from openprogram.runtime.events.shell_hooks import reload_config_hooks

    hooks_cfg = cfg.get("hooks") if isinstance(cfg.get("hooks"), dict) else None
    reload_config_hooks(hooks_config=hooks_cfg)


def _apply_sandbox_policy(_cfg: dict[str, Any], changed: tuple[str, ...]) -> None:
    if not _section_changed(changed, "sandbox"):
        return
    from openprogram.host import sandbox as sandbox_mod
    from openprogram.state.user.config import clear_config_cache

    clear_config_cache()
    bwrap_probe = getattr(sandbox_mod, "_bwrap_unavailable_reason", None)
    if hasattr(bwrap_probe, "cache_clear"):
        bwrap_probe.cache_clear()


def _apply_mesh_relays(_cfg: dict[str, Any], changed: tuple[str, ...]) -> None:
    if not _section_changed(changed, "mesh"):
        return
    from openprogram.operations.worker import control_plane_daemons as cpd
    from openprogram.state.mesh_use import use_changed

    use_changed()  # ``mesh.discoverable`` may start or end it.
    daemons = getattr(cpd, "_DEFAULT_DAEMONS", None)
    if daemons is not None:
        daemons.trigger_mesh_sync()


def install_default_reload_hooks(reloader: ConfigReloader) -> None:
    reloader.register_hook("spend_circuit_breaker", _apply_spend_caps)
    reloader.register_hook("rate_limit_validation", _apply_rate_limit)
    reloader.register_hook("dlp_policy", _apply_dlp_policy)
    reloader.register_hook("hooks_registry", _apply_hooks_registry)
    reloader.register_hook("sandbox_policy", _apply_sandbox_policy)
    reloader.register_hook("mesh_relays", _apply_mesh_relays)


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
