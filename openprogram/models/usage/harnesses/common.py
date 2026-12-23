"""Small helpers the readers share."""
from __future__ import annotations

import os
import re
import shlex
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from openprogram.models import part_ports

PROMPT_CHARS = 160

#: The gateway, which connects the agents, sits above usage: what it tells the
#: readers arrives here (``openprogram.models.lower_layers``).
_gateway: dict[str, Callable[..., Any]] = part_ports.filled(__name__)


def started_by(agent: str) -> list[str]:
    """What a command line given to the user runs in place of ``agent``'s own
    command while OpenProgram's settings start it (Windows); empty otherwise."""
    provider = _gateway.get("started_by")
    return provider(agent) if provider else []


def parse_ts(value) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


#: What one of cmd, PowerShell and Git Bash still reads inside double quotes
#: (``%``, ``$``, a backtick, ``!``), and the typographic quotation marks,
#: which PowerShell takes for the plain ones.
_READ_IN_QUOTES = re.compile("[%$`!\u2018-\u201b\u201c-\u201e]")


def in_folder(cwd: Optional[str], run: str, program: Sequence[str] = ()) -> str:
    """The command line that runs ``run`` in the folder ``cwd``, to paste into
    a terminal. ``program`` runs in place of ``run``'s first word (Windows).

    On Windows that may be cmd, PowerShell or Git Bash, which share no way to
    chain two commands and quote a path differently. ``cmd /s/c "…"`` is read
    alike by all three: ``cd /d`` takes a path with blanks unquoted, ``^``
    keeps cmd's own characters in it, and Git Bash, which rewrites ``/c`` as a
    path, leaves ``/s/c`` alone. With a ``program``, whose path may need
    quotes, or a folder one of the shells reads something in even inside
    quotes, ``powershell -Command "…"`` takes its place. A folder of another
    kind (a WSL or network one, which cmd can't be in) keeps the POSIX form."""
    here = sys.platform == "win32" and (not cwd or re.match(r"[A-Za-z]:[\\/]", cwd))
    folder = (cwd or "").replace("/", "\\")
    if here and (program or _READ_IN_QUOTES.search(folder)):
        steps = [f"Set-Location -LiteralPath {_ps_literal(folder)} -ErrorAction Stop"] if cwd else []
        if program:
            steps.append(" ".join(["&", *map(_ps_literal, program), run.partition(" ")[2]]))
        else:
            # cmd starts npm's .cmd; PowerShell takes its .ps1, which the
            # execution policy may forbid
            steps.append(f"cmd /s/c {run}")
        return f'powershell -NoProfile -Command "{"; ".join(steps)}"'
    if not cwd:
        return run
    if here:
        folder = re.sub(r"([&^()<>|])", r"^\1", folder)
        return f'cmd /s/c "cd /d {folder}&& {run}"'
    return f"cd {shlex.quote(cwd)} && {run}"


def _ps_literal(value: str) -> str:
    """``value`` as a PowerShell expression that stays as it is inside double
    quotes in cmd, PowerShell and Git Bash: a character one of them reads there
    is given by its number."""
    if not _READ_IN_QUOTES.search(value):
        return "'" + value.replace("'", "''") + "'"
    parts = re.split(f"({_READ_IN_QUOTES.pattern})", value)
    # a string comes first, so that + joins text
    words = [f"[char]{ord(part)}" if i % 2 else "'" + part.replace("'", "''") + "'"
             for i, part in enumerate(parts) if part or i == 0]
    return "(" + "+".join(words) + ")"


def cut_prompt(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= PROMPT_CHARS else text[: PROMPT_CHARS - 1] + "…"


def real_homes(paths: list[Path]) -> list[Path]:
    """Existing folders, each once by its real path."""
    seen: set[str] = set()
    out: list[Path] = []
    for path in paths:
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        if real in seen or not os.path.isdir(real):
            continue
        seen.add(real)
        out.append(Path(real))
    return out
