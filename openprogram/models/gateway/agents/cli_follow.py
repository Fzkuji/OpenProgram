"""Optional desktop defaults that follow their corresponding terminal CLI.

Only the source choice (OpenProgram gateway versus the desktop's own native
source) and its default model follow. Session model choices remain local.
"""
from __future__ import annotations

import threading
from typing import Any

from openprogram.host._platform.language import speaking

from ..edit import Explained
from .engine import AgentConfigError

FOLLOWERS = {
    "codex": "codex_cli",
    "claude_desktop": "claude_code",
    "antigravity": "agy",
}

#: The last failure of each follow, in English and in Chinese.
_ERRORS: dict[str, tuple[str, str]] = {}


class NotFollowed(Explained, ValueError):
    """Why a desktop app does not follow its CLI."""
_LOCK = threading.RLock()


def source_id(desktop_id: str) -> str | None:
    return FOLLOWERS.get(desktop_id)


def _available(agent_id: str) -> bool:
    """The CLI is here to be followed.

    agy counts by its command alone: ``installed`` is also true for the
    settings folder a removed agy leaves behind, and ``agy.follow_model``
    needs the command.
    """
    from . import find
    agent = find(agent_id)
    if agent is None:
        return False
    try:
        return bool(agent.bin_path() if agent_id == "agy" else agent.installed())
    except OSError:
        # Its files cannot be read, so there is no model to follow.
        return False


def _backup(desktop_id: str) -> dict[str, Any] | None:
    from openprogram.state.user.config import read_config
    value = ((read_config().get("harnesses") or {}).get(desktop_id) or {}).get("follow_cli_backup")
    return value if isinstance(value, dict) and value.get("source") in {"native", "openprogram"} else None


def _save_backup(desktop_id: str, value: dict[str, Any] | None) -> None:
    from openprogram.state.user.config import update_config

    def update(cfg: dict) -> None:
        harnesses = cfg.setdefault("harnesses", {})
        row = harnesses.setdefault(desktop_id, {})
        if value is None:
            row.pop("follow_cli_backup", None)
            if not row:
                harnesses.pop(desktop_id, None)
            if not harnesses:
                cfg.pop("harnesses", None)
        else:
            row["follow_cli_backup"] = value

    update_config(update)


def _setting(desktop_id: str) -> bool:
    from openprogram.state.settings import setting_value
    return bool(setting_value(f"harnesses.{desktop_id}.follow_cli_enabled"))


def _set_setting(desktop_id: str, enabled: bool) -> None:
    from openprogram.state.settings import set_setting
    result = set_setting(f"harnesses.{desktop_id}.follow_cli_enabled", enabled)
    if result.get("error"):
        raise NotFollowed(result["error"], zh=result.get("error_zh") or "")


def _source_model(source: str, *, release_followed_gateway: bool) -> str:
    from . import find
    if source == "agy":
        from .agy import follow_model
        return follow_model(release_followed_gateway=release_followed_gateway)
    agent = find(source)
    if agent is None:
        raise NotFollowed(f"{source} is not available", zh=f"没有 {source}")
    from .engine import status
    with speaking("en"):  # its words are kept, with the Chinese beside them
        row = status(source)
    if row.get("config", {}).get("error"):
        raise NotFollowed(f"Could not read {agent.name}'s model source: {row['config']['error']}",
                         zh=f"无法读取 {agent.name} 的模型来源：{row['config']['error']}")
    if not row.get("config", {}).get("applied"):
        # The CLI uses its own provider; the desktop must use its own native
        # provider too. Credentials and vendor-specific config are not copied.
        return ""
    model = str((row.get("values") or {}).get("model") or "")
    if not model or "/" not in model:
        raise NotFollowed(f"Could not read {agent.name}'s OpenProgram model", zh=f"无法读取 {agent.name} 使用的 OpenProgram 模型")
    return model


def _set_desktop_model(desktop: str, model: str) -> None:
    from .engine import connect, disconnect, status
    if not model:
        row = status(desktop)
        if row.get("config", {}).get("applied"):
            disconnect(desktop)
        return
    from .lifecycle import automatic_options
    row = status(desktop)
    if row.get("config", {}).get("applied") and (row.get("values") or {}).get("model") == model:
        return
    backup = _backup(desktop) or {}
    values = dict(backup.get("values") or {})
    values.update(row.get("values") or {})
    values["model"] = model
    connect(desktop, values, options=automatic_options(desktop))


def _restore(desktop: str) -> None:
    from .engine import connect, disconnect, status
    backup = _backup(desktop)
    if backup is None:
        return
    row = status(desktop)
    if backup and backup.get("source") == "openprogram" and backup.get("model"):
        from .lifecycle import options_for
        values = dict(backup.get("values") or {})
        values.update(row.get("values") or {})
        values["model"] = backup["model"]
        if not row.get("config", {}).get("applied") or (row.get("values") or {}).get("model") != backup["model"]:
            connect(desktop, values, options=options_for(desktop))
    elif row.get("config", {}).get("applied"):
        disconnect(desktop)


def _sync(desktop: str, *, release_followed_gateway: bool = False) -> None:
    source = FOLLOWERS[desktop]
    if not _available(source):
        raise NotFollowed(f"{source} is not installed", zh=f"没有安装 {source}")
    model = _source_model(source, release_followed_gateway=release_followed_gateway)
    _set_desktop_model(desktop, model)
    _ERRORS.pop(desktop, None)


def set_follow(desktop: str, enabled: bool) -> None:
    """Apply an explicit toggle, retaining the independent source/model."""
    from .engine import status
    if desktop not in FOLLOWERS:
        raise NotFollowed(f"{desktop} does not support following a CLI", zh=f"{desktop} 不支持跟随 CLI")
    with _LOCK:
        was_enabled = _setting(desktop)
        if enabled:
            if not _available(FOLLOWERS[desktop]):
                raise NotFollowed(f"{FOLLOWERS[desktop]} is not installed", zh=f"没有安装 {FOLLOWERS[desktop]}")
            if _backup(desktop) is None:
                row = status(desktop)
                config = row.get("config", {})
                model = str((row.get("values") or {}).get("model") or "")
                _save_backup(desktop, {
                    "source": "openprogram" if config.get("applied") else "native",
                    "model": model,
                    "values": dict(row.get("values") or {}),
                })
            try:
                _set_setting(desktop, True)
                _sync(desktop)
            except Exception as exc:
                _ERRORS[desktop] = str(exc), getattr(exc, "zh", "")
                if not was_enabled:
                    try:
                        _restore(desktop)
                    except Exception:
                        _set_setting(desktop, False)
                        raise
                    else:
                        _save_backup(desktop, None)
                        _set_setting(desktop, False)
                        _ERRORS.pop(desktop, None)
                raise
            return
        if was_enabled:
            try:
                _restore(desktop)
                _set_setting(desktop, False)
            except Exception as exc:
                _ERRORS[desktop] = str(exc), getattr(exc, "zh", "")
                raise
        _save_backup(desktop, None)
        _ERRORS.pop(desktop, None)


def leave(desktop: str) -> None:
    """Stop following with the desktop's source as it is: the user
    disconnects it, which the next :func:`reconcile` would undo."""
    if desktop not in FOLLOWERS or not (_setting(desktop) or _backup(desktop)):
        return
    with _LOCK:
        if _setting(desktop):
            _set_setting(desktop, False)
        _save_backup(desktop, None)
        _ERRORS.pop(desktop, None)


def sync_source(source: str) -> list[str]:
    """Refresh enabled desktop followers after a source CLI setting changes."""
    refreshed = []
    with _LOCK:
        for desktop, source_id_ in FOLLOWERS.items():
            if source_id_ != source or not _setting(desktop):
                continue
            try:
                _sync(desktop, release_followed_gateway=True)
                refreshed.append(desktop)
            except (AgentConfigError, OSError, ValueError) as exc:
                _ERRORS[desktop] = str(exc), getattr(exc, "zh", "")
    return refreshed


def reconcile() -> None:
    """Reapply saved follows after normal gateway rewire at Worker startup."""
    with _LOCK:
        for desktop, source in FOLLOWERS.items():
            if not _setting(desktop):
                if _backup(desktop):
                    try:
                        _restore(desktop)
                        _save_backup(desktop, None)
                        _ERRORS.pop(desktop, None)
                    except (AgentConfigError, OSError, ValueError) as exc:
                        _ERRORS[desktop] = str(exc), getattr(exc, "zh", "")
                continue
            try:
                _sync(desktop, release_followed_gateway=True)
            except (AgentConfigError, OSError, ValueError) as exc:
                _ERRORS[desktop] = str(exc), getattr(exc, "zh", "")


def row_fields(desktop: str) -> dict[str, Any]:
    source = FOLLOWERS.get(desktop)
    if source is None:
        return {}
    enabled = _setting(desktop)
    available = _available(source)
    if not available and not enabled:
        return {}
    fields: dict[str, Any] = {"follow_cli_enabled": _setting(desktop), "follow_cli_source": source}
    if enabled and not available:
        fields.update(follow_cli_error=f"{source} is not installed", follow_cli_error_zh=f"没有安装 {source}")
    if desktop in _ERRORS:
        fields["follow_cli_error"], fields["follow_cli_error_zh"] = _ERRORS[desktop]
    return fields


def remember_independent_fields(desktop: str, values: dict[str, Any]) -> None:
    """Retain explicit non-model edits while a desktop follows a CLI."""
    with _LOCK:
        backup = _backup(desktop)
        if backup is None or not values:
            return
        previous = dict(backup.get("values") or {})
        previous.update({key: value for key, value in values.items() if key != "model"})
        _save_backup(desktop, {**backup, "values": previous})
