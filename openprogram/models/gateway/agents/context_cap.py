"""The longest context window an outside agent is told of any model.

After yetone/magpie ``internal/settings/settings.go`` (``ContextCap``,
``Capped``) and ``internal/agent/route.go`` (``unknownWindow``) (MIT
License, Copyright (c) yetone). One cap, the setting
``harnesses.context_cap`` in tokens, holds every window an agent's config is
told, in place of setting each model's: a model's own window longer than it
is told the cap, and so is the default an agent gives a model whose window
the catalog doesn't know (ZCode's, Crush's, Snow's and WorkBuddy's 200000;
Kimi's, jcode's, Vibe's, AtomCode's, OpenClaw's, Dim's, Pencil's, VS Code's,
Zed's, Zoo Code's and Copilot for JetBrains' 128000). It only lowers: a window
shorter than the cap, or one not known (0), is told as it is. 0, the default,
is no cap. Known windows are held where the gateway's model rows are made
(``conversion.enabled_model_refs``, magpie ``Provider.WindowOf``), so every
agent and the gateway's own model list read them capped.
"""
from __future__ import annotations


def cap() -> int:
    """The cap in tokens, 0 for none (and when the setting can't be read)."""
    try:
        from openprogram.state.settings import setting_value
        value = setting_value("harnesses.context_cap")
    except Exception:  # noqa: BLE001 - an unreadable config caps nothing
        return 0
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def capped(window: int) -> int:
    """``window`` under the cap: no longer than it, and as it was when the cap
    is off, is longer than ``window``, or ``window`` is not known (0)."""
    limit = cap()
    if limit > 0 and window > limit:
        return limit
    return window


def unknown_window(default: int) -> int:
    """The window an agent is told of a model whose own isn't known: the
    agent's ``default``, held to the cap like every known window."""
    return capped(default)
