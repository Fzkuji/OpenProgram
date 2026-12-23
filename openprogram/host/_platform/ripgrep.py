"""The ripgrep program (``rg``) the search tools run."""
from __future__ import annotations

from functools import lru_cache
import importlib.metadata
import os
from pathlib import Path
import shutil


def ripgrep() -> str | None:
    """The path of ``rg``: the computer's own, else the one the ``ripgrep-bin`` package installs."""
    own = shutil.which("rg")
    return os.path.abspath(own) if own else bundled_ripgrep()


@lru_cache(maxsize=1)
def bundled_ripgrep() -> str | None:
    """``rg`` from ``ripgrep-bin``. The package's own record names the file: the
    folder an installer puts programs in is on no ``PATH`` of a packaged runtime."""
    try:
        files = importlib.metadata.files("ripgrep-bin") or []
    except importlib.metadata.PackageNotFoundError:
        return None
    for file in files:
        if file.name in ("rg", "rg.exe"):
            program = Path(file.locate()).resolve()
            if program.is_file():
                return str(program)
    return None
