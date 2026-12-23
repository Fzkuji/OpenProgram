"""What the gateway's Claude plan needs of the person's Claude Code.

The Claude plan (``claude_plan.py``, ``claude_plan_warm.py``) answers a
caller by running the person's own Claude Code. Which Claude Code is
installed, how to start it, and its stream-JSON process belong to the
runtime's Claude Code harness (``runtime/harnesses/claude_code/client.py``),
which sits above the models layer. The runtime hands them down through this
port when it loads (``runtime.lower_layers``); each behaviour imports the
client when it is called, so a test that replaces a client function is what
the gateway sees.

Without the runtime loaded no Claude Code is found, so the plan says Claude
Code isn't installed and never starts one.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Optional

_behaviours: dict[str, Callable[..., Any]] = {}

BEHAVIOURS = frozenset({"binary", "command", "process", "process_error", "start_argv"})


class _NeverRaised(Exception):
    """The process error while no Claude Code process can run."""


def register(**behaviours: Callable[..., Any]) -> None:
    """Install the runtime's answer for each named behaviour."""
    unknown = set(behaviours) - BEHAVIOURS
    if unknown:
        raise ValueError(f"unknown Claude Code behaviours: {sorted(unknown)}")
    _behaviours.update(behaviours)


def binary() -> Optional[str]:
    """The Claude Code to run, or None when none is installed."""
    found = _behaviours.get("binary")
    return found() if found else None


def command(exe: str) -> list[str]:
    """How to start ``exe`` (npm's ``claude.cmd`` goes through ``cmd.exe``)."""
    found = _behaviours.get("command")
    return found(exe) if found else [exe]


def start_argv(argv: list[str], env: dict[str, str]) -> list[str]:
    """``argv``, complete, as ``subprocess`` starts it with every argument as
    given, a batch file's included. ``ValueError`` where Windows cannot."""
    found = _behaviours.get("start_argv")
    return found(argv, env) if found else argv


def process(argv: list[str], *, cwd: str, env: dict[str, str]) -> Any:
    """A Claude Code process in stream-JSON mode, not started yet
    (``ClaudeProcess``: ``send``, ``control``, ``messages``, ``stderr_tail``…)."""
    found = _behaviours.get("process")
    if found is None:
        raise LookupError("Claude Code's runtime isn't loaded")
    return found(argv, cwd=cwd, env=env)


def process_error() -> type[BaseException]:
    """What a process raises when Claude Code ended before it was told."""
    found = _behaviours.get("process_error")
    return found() if found else _NeverRaised


__all__ = ["BEHAVIOURS", "binary", "command", "process", "process_error", "register", "start_argv"]
