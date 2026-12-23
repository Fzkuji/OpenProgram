"""An installed program that runs a Python script: a shell script, on Windows a batch file."""
from __future__ import annotations

import sys
from pathlib import Path


def install(path: Path, script: Path) -> Path:
    """``path``, with ``.cmd`` on Windows, running ``script`` with the arguments it is given."""
    if sys.platform == "win32":
        path = path.with_name(path.name + ".cmd")
        path.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        path.chmod(0o755)
    return path
