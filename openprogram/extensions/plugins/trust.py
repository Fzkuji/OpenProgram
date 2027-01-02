"""Trust 等级持久化。

存于 ``~/.openprogram/plugin-trust.json``：``{name: "verified"|"community"|"untrusted"}``。
未列入的插件默认 ``community``（用户显式安装后可直接启用）；显式降级为 ``untrusted`` 的插件仍被拒绝启用。
文件存在但无法读取时，不知道哪些插件被降级：每个插件都按 ``untrusted`` 处理，也不覆盖该文件。
"""
from __future__ import annotations

import json
from typing import Literal

from openprogram.host._platform.filesystem import write_json_atomic
from openprogram.host._platform.language import Both

from . import paths

TrustLevel = Literal["verified", "community", "untrusted"]
VALID: tuple[str, ...] = ("verified", "community", "untrusted")


class TrustUnreadable(OSError):
    """``plugin-trust.json`` is there and cannot be read."""


def known() -> dict[str, str]:
    """The level of each plugin that has one. Raises :class:`TrustUnreadable`."""
    f = paths.trust_file()
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(level in VALID for level in data.values()):
            raise ValueError("it holds no trust levels")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise TrustUnreadable(Both(
            f"{f} cannot be read, so every plugin counts as untrusted: {exc}. Restore the file from a backup, "
            "or delete it to begin without trust levels",
            f"无法读取 {f}，因此所有插件都按不受信任处理：{exc}。请从备份恢复该文件，或将其删除以重新开始",
        )) from exc
    return {str(k): v for k, v in data.items()}


def problem() -> str:
    """Why the levels or the pins cannot be read, ``""`` when they can. Until then
    no plugin is installed, updated or turned on."""
    from openprogram.state.safeguards.extension_supply_chain import get_extension_supply_chain_store

    try:
        known()
    except TrustUnreadable as exc:
        return Both.of(exc)
    return get_extension_supply_chain_store().problem()


def get_trust(name: str) -> str:
    try:
        return known().get(name, "community")
    except TrustUnreadable:
        return "untrusted"


def set_trust(name: str, level: str) -> None:
    if level not in VALID:
        raise ValueError(f"invalid trust level: {level}")
    paths.sanitize_name(name)
    write_json_atomic(paths.trust_file(), {**known(), name: level}, ensure_ascii=False)


def forget(name: str) -> None:
    """No level is kept for a plugin that is gone."""
    d = known()
    if d.pop(name, None) is not None:
        write_json_atomic(paths.trust_file(), d, ensure_ascii=False)
