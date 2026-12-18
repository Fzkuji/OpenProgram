"""Leave out what third-party packages import for features OpenProgram never uses.

On Windows every module a process loads costs a few milliseconds, so a package
that imports a whole command-line toolkit it does not need is paid for at
every start (docs/reference/design/runtime/operations/startup-latency.html).
The CLI and the Worker call :func:`install` before anything else; a library
embedding OpenProgram is left as it is.

``httpx._main``
    httpx's ``__init__`` imports its own command-line client when it can, and
    with it ``click``, ``rich`` and ``pygments``: about 80 modules, for
    ``httpx.main``, the ``httpx`` console script, which no OpenProgram process
    runs. Refused, httpx falls back to its own stub of ``main`` (httpx's
    ``try: from ._main import main except ImportError``).

:func:`on_use` stands for a module that is imported where an attribute of it
is first read. A module that names ``httpx`` in its handlers only, say, writes
``httpx = on_use("httpx")`` and keeps writing ``httpx.Client``; the Worker
then does not load httpx and its transport (about 80 modules) to bind its port.
"""
from __future__ import annotations

import importlib
import sys
from typing import Any

#: Modules no OpenProgram process imports; each falls back as described above.
LEFT_OUT = ("httpx._main",)


def install() -> None:
    """Refuse :data:`LEFT_OUT` for the rest of this process, unless already loaded."""
    for name in LEFT_OUT:
        sys.modules.setdefault(name, None)  # type: ignore[arg-type]


class on_use:  # noqa: N801 - stands in for a module name
    """A module imported when one of its attributes is first read.

    Each read goes to the module in ``sys.modules``, so a test that patches an
    attribute of the real module is seen. Not for a module whose attributes
    are read as the importing module loads (a base class, a default value):
    that reads it at once.
    """

    __slots__ = ("_name", "__dict__")

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        return getattr(importlib.import_module(self._name), attr)

    def __repr__(self) -> str:
        return f"<{self._name}, imported on use>"


__all__ = ["LEFT_OUT", "install", "on_use"]
