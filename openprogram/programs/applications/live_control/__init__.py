"""Live Control, as a built-in OpenProgram application.

A voice model hears the user and sees the screen, answers, and points at
things on it. What is to be done, spoken or typed, one Agent turn in the
user's conversation does with ``computer_use``; when it says that it has
finished, a look at the screen decides whether that is so. Esc twice, "stop"
and a pause end or halt it.

Core server routes and host probes look up the ``live_control`` service via
``openprogram.programs._host.services.lookup("live_control")`` and never import
this package directly.
"""
from __future__ import annotations

TITLE = "Live Control"
DESCRIPTION = (
    "Stream your screen and voice so an agent can watch, annotate, "
    "and act on your computer in real time."
)
TITLE_ZH = "实时控制"
DESCRIPTION_ZH = "实时共享屏幕与语音，让 Agent 边看边听、即时标注并操控你的电脑。"
ICON = "live-control"


def setup(ctx) -> None:
    """Register the live_control service and clean up active sessions on disable."""
    from . import session
    from .service import SERVICE, LiveControlService

    ctx.provide(SERVICE, LiveControlService())

    def stop_live() -> None:
        active = session.active()
        if active is not None:
            active.stop_sync("disabled")

    ctx.effect(stop_live, "stop live control")
