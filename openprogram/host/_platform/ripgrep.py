"""The ripgrep program (``rg``) that the search tools run and that commands find on ``PATH``."""
from __future__ import annotations

import contextlib
from functools import lru_cache
import importlib.metadata
import os
from pathlib import Path
import shutil
import tempfile

from .filesystem import replace_file


def ripgrep() -> str | None:
    """The path of ``rg``: the computer's own, else the one the ``ripgrep-bin`` package installs."""
    own = shutil.which("rg")
    if own and os.path.dirname(os.path.abspath(own)) not in _offered:
        return os.path.abspath(own)
    return bundled_ripgrep()


#: The folders ``offer_bundled_ripgrep`` has put on ``PATH``.
_offered: set[str] = set()


def offer_bundled_ripgrep(folder: Path) -> bool:
    """Let the commands this process starts find the bundled ``rg`` by its name; ``False`` when there is no need.

    The folder an installer puts programs in also holds the runtime's own
    Python, so not that one but ``folder`` goes on ``PATH``, with a copy of
    ``rg`` as its only file. It goes last: a ``rg`` the user installs comes first.
    """
    folder = Path(os.path.abspath(folder))
    found = shutil.which("rg")
    # A Worker started from a terminal or a command of the one before it has the folder on its ``PATH``.
    inherited = found is not None and os.path.normcase(os.path.dirname(os.path.abspath(found))) == os.path.normcase(folder)
    if found and not inherited or (program := bundled_ripgrep()) is None:
        return False
    source = Path(program)
    offered = folder / source.name
    wanted = source.stat()
    try:
        there = offered.stat()
        same = (there.st_size, int(there.st_mtime)) == (wanted.st_size, int(wanted.st_mtime))
    except OSError:
        same = False
    if not same:
        offered.parent.mkdir(parents=True, exist_ok=True)
        descriptor, copy = tempfile.mkstemp(dir=offered.parent, prefix=".rg-")
        os.close(descriptor)
        try:
            shutil.copy2(source, copy)
            os.chmod(copy, 0o755)
            replace_file(copy, offered)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(copy)
            if not offered.is_file():  # An older copy that is running stays, and serves as well.
                raise
    _offered.add(str(offered.parent))
    if not inherited:
        os.environ["PATH"] = os.pathsep.join(filter(None, (os.environ.get("PATH", ""), str(offered.parent))))
    return not (inherited and same)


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
