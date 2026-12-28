"""Permission modes and rule sets: the values every permission decision uses.

Session settings (``conversation.session_settings.session_config``) store these values and
re-export them; the permission package reads them from here, so it never
imports the conversation package.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

# 权限模式规范值（保留驼峰）。见 docs/reference/design/runtime/security/permission-decision.html。
# normalize_permission 做大小写不敏感匹配，所以 "acceptedits" 也能规回 "acceptEdits"。
# 对齐 Claude Code 网页端 Mode 菜单：Manual / Auto / Plan / Bypass permissions。
# 内部值 ask=Manual、auto=固定规则（选择后才由模型审查）、bypass=Bypass permissions。
VALID_PERMISSION = {"ask", "acceptEdits", "plan", "auto", "bypass"}
# The shipped product default when neither the session, its project, nor
# ``tools.default_permission_mode`` sets one: Bypass permissions.
# The Web composer shows the same default (use-permission-mode.ts).
DEFAULT_PERMISSION = "bypass"


def auto_review_by_model() -> bool:
    """Whether Auto has a model review the calls its rules do not settle
    (``tools.auto_mode_review`` = ``model``). The default, ``rules``, makes no
    model call: fixed rules decide, as in Codex (what stays inside the workspace
    and the sandbox runs; a known-dangerous command or a write outside asks) and
    OpenCode (allow by default, ask for an outside directory)."""
    try:
        from openprogram.state.settings import setting_value
        return setting_value("tools.auto_mode_review") == "model"
    except Exception:  # noqa: BLE001 - settings unreadable: the default
        return False
_PERMISSION_BY_LOWER = {m.lower(): m for m in VALID_PERMISSION}


def global_default_permission() -> str:
    """Instance-wide default permission mode from ``tools.default_permission_mode``, else ``DEFAULT_PERMISSION``."""
    try:
        from openprogram.state.user.config import read_config
        cfg = read_config() or {}
        tools_cfg = cfg.get("tools") if isinstance(cfg, dict) else None
        raw = tools_cfg.get("default_permission_mode") if isinstance(tools_cfg, dict) else None
        return normalize_permission(raw) or DEFAULT_PERMISSION
    except Exception:
        return DEFAULT_PERMISSION


@dataclass
class PermissionRules:
    """用户在运行时叠加的 allow/deny/ask 规则。三个平行 list，behavior 由
    规则住在哪个 list 决定。规则字符串语法见 openprogram/runtime/permissions/rule.py。
    见 docs/reference/design/runtime/security/permission-decision.html。"""
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    ask: list[str] = field(default_factory=list)

def normalize_permission(value: Any) -> Optional[str]:
    """The canonical mode for ``value`` (any letter case), or None."""
    if value is None:
        return None
    # 大小写不敏感：驼峰档 acceptEdits 传入任意大小写都规回规范值。
    return _PERMISSION_BY_LOWER.get(str(value).strip().lower())


def resolve_mode(session_value: Any, project_value: Any = None) -> str:
    """The conversation's mode, else its project's, else ``global_default_permission()``.

    An illegal value counts as absent.
    """
    return normalize_permission(session_value) or normalize_permission(project_value) or global_default_permission()


def as_permission_rules(value: Any) -> Optional[PermissionRules]:
    """dict / PermissionRules → PermissionRules；其余 → None。"""
    if isinstance(value, PermissionRules):
        return value
    if isinstance(value, dict):
        return PermissionRules(
            allow=_as_str_list(value.get("allow")),
            deny=_as_str_list(value.get("deny")),
            ask=_as_str_list(value.get("ask")),
        )
    return None


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if str(v)]
    return []


__all__ = [
    "DEFAULT_PERMISSION", "VALID_PERMISSION", "PermissionRules",
    "as_permission_rules", "global_default_permission", "normalize_permission", "resolve_mode",
]
