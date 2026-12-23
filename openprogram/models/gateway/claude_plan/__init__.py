"""Claude Code subscription plan bridge, interactive TUI driver, MCP helper, and warm-up."""
import os


def pseudo_terminal() -> bool:
    """Whether ``tui.py`` can run Claude Code's interactive mode here: in a
    POSIX pseudo-terminal, or a Windows pseudo console (ConPTY). Elsewhere
    every run is ``claude -p``."""
    if os.name == "posix":
        return True
    from openprogram.host._platform.terminal import interactive_pty_available
    return interactive_pty_available()
