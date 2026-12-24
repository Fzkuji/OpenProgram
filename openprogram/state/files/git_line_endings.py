"""The user's ``core.autocrlf``, for git commands that read no user or system configuration.

Git for Windows sets it in the system's configuration, so a checkout has CRLF
lines where the repository has LF. A git command that leaves that
configuration out would find every such file changed, and commit the CRLF.
"""
from __future__ import annotations

import os
from pathlib import Path

from openprogram.host._platform.process_ownership import run_with_deadline


def line_ending_options(repository: str | Path) -> list[str]:
    """The setting that holds in ``repository`` as options of a git command, on Windows."""
    if os.name != "nt":
        return []
    found = run_with_deadline(["git", "config", "--get", "core.autocrlf"], cwd=str(repository),
                              text=True, encoding="utf-8", errors="replace", timeout=30.0)
    value = found.stdout.strip().lower()
    return ["-c", f"core.autocrlf={value}"] if value in ("true", "false", "input") else []


__all__ = ["line_ending_options"]
