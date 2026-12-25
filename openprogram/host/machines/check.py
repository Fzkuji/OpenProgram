"""Reachability checks: one quick round trip to a machine.

Each connection method brings its own ``check``; this module only asks the
machine's method and names none.
"""
from __future__ import annotations

from openprogram.host._platform.language import Both, chinese_of


def check_machine(machine) -> tuple[bool, str]:
    """Check ``machine`` through its connection method; a method without a check has nothing to check.

    The sentence is kept (``status.note``), so it carries its Chinese (``Both``)."""
    if machine.connection is None:
        return False, Both("it has no connection", "它没有设置连接")
    kind = machine.kind
    if kind is None:
        return False, Both(f"the connection method {machine.method!r} is not available in this installation",
                           f"当前安装不支持连接方式 {machine.method!r}")
    if kind.check is None:
        return True, Both("Nothing to check", "无需检查")
    try:
        return kind.check(machine)
    except Exception as exc:
        return False, Both(f"{kind.label}: {exc}", f"{kind.label_zh or kind.label}：{chinese_of(exc) or exc}")
