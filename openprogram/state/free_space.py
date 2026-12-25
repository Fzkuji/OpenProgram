"""How much space the disk of the state directory has, judged by the owner's setting."""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.disk_space import NO_ROOM_BELOW, space_of

WARN_SETTING = "storage.warn_free_gb"


def free_space() -> dict[str, Any] | None:
    """``free`` and ``total`` bytes, and as ``level`` whether that is ``ok``, ``low`` (below what
    Settings names) or ``full`` (no turn begins); None when the disk cannot be asked."""
    from openprogram.state.paths import get_state_dir
    from openprogram.state.settings import setting_value

    space = space_of(get_state_dir())
    if space is None:
        return None
    try:
        warn = int(float(setting_value(WARN_SETTING) or 0) * 1024 ** 3)
    except (TypeError, ValueError):
        warn = 0
    level = "full" if space.free < NO_ROOM_BELOW else "low" if space.free < warn else "ok"
    return {"free": space.free, "total": space.total, "level": level, "warn_below": warn}


__all__ = ["WARN_SETTING", "free_space"]
