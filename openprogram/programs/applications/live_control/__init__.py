"""Live Control, as a built-in OpenProgram application.

Streams change-gated screen frames and user voice/text instructions to any
configured OpenProgram model, executes line-by-line commands as they stream,
overlaps fast decision-model risk/completion checks, renders on-screen
annotations through the desktop overlay, and keeps the user in charge via
dry-run/background/drive modes and an Esc x2 / physical-input killswitch.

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
