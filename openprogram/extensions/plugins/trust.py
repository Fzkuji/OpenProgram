"""Trust 等级持久化。

存于 ``~/.openprogram/plugin-trust.json``：``{name: "verified"|"community"|"untrusted"}``。
未列入的插件默认 ``community``（用户显式安装后可直接启用）；显式降级为 ``untrusted`` 的插件仍被拒绝启用。
"""
from __future__ import annotations

import logging
import json
from typing import Literal

from . import paths

_log = logging.getLogger(__name__)

TrustLevel = Literal["verified", "community", "untrusted"]
VALID: tuple[str, ...] = ("verified", "community", "untrusted")


def _load() -> dict[str, str]:
    f = paths.trust_file()
    if not f.exists():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, ValueError):
        _log.warning("plugin trust file %s unreadable; treating as empty", f,
                     exc_info=True)
    return {}


def _save(d: dict[str, str]) -> None:
    paths.trust_file().write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def get_trust(name: str) -> str:
    return _load().get(name, "community")


def set_trust(name: str, level: str) -> None:
    if level not in VALID:
        raise ValueError(f"invalid trust level: {level}")
    paths.sanitize_name(name)
    d = _load()
    d[name] = level
    _save(d)


def forget(name: str) -> None:
    """No level is kept for a plugin that is gone."""
    d = _load()
    if d.pop(name, None) is not None:
        _save(d)
