"""Which app's conversations a changed file belongs to.

The live loop (``live``) is told of every change under the apps' folders, and
those folders hold much besides conversations: databases of logs, the
``-shm`` file SQLite touches on every read (the sync's own reads too), a
subagent's transcript, a tool's saved output. Here a path is one of:

* ``FILE``: one conversation's own file (a transcript, a rollout, a log);
* ``LIST``: what an app lists its conversations from (its database, the
  Claude app's session files);
* ``RUNNING``: Claude Code's registry of running sessions;
* nothing the sync reads, for anything else.
"""
from __future__ import annotations

import os
import re
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from . import antigravity, cursor, deepseek_harness
from .model import ANTIGRAVITY, CLAUDE_CODE, CODEX, CURSOR, DEEPSEEK_HARNESS, HERMES


class Kind(Enum):
    FILE = "file"
    LIST = "list"
    RUNNING = "running"


Rule = Callable[[tuple[str, ...]], Optional[Kind]]

_CODEX_STATE = re.compile(r"state_\d+\.sqlite(?:-wal)?")
_ANTIGRAVITY_LIST = "conversation_summaries.db"


def _store(name: str) -> tuple[str, str]:
    """The files a write to an SQLite store moves: the store and its write-ahead log."""
    return name, f"{name}-wal"


def _claude_transcript(parts: tuple[str, ...]) -> Optional[Kind]:
    # Deeper ones are a session's subagents' and saved tool outputs, part of its own transcript.
    return Kind.FILE if len(parts) == 2 and parts[1].endswith(".jsonl") else None


def _claude_registry(parts: tuple[str, ...]) -> Optional[Kind]:
    return Kind.RUNNING if len(parts) == 1 and parts[0].endswith(".json") else None


def _claude_app(parts: tuple[str, ...]) -> Optional[Kind]:
    return (Kind.LIST if len(parts) == 3 and parts[2].startswith("local_") and parts[2].endswith(".json")
            else None)


def _deepseek(parts: tuple[str, ...]) -> Optional[Kind]:
    if parts == ("storages", "workspace.json"):
        return Kind.LIST
    return Kind.FILE if len(parts) == 4 and parts[0] == "sessions" and parts[3] == deepseek_harness.LOG_NAME else None


_CODEX_LIST_FILES = frozenset({
    *_store(".codex-global-state.sqlite"),
    ".codex-global-state.json",
    "session_index.jsonl",
})
_CODEX_CATALOG_FILES = frozenset(_store("codex.db"))


def _codex(parts: tuple[str, ...]) -> Optional[Kind]:
    if len(parts) == 1 and (_CODEX_STATE.fullmatch(parts[0]) or parts[0] in _CODEX_LIST_FILES):
        return Kind.LIST
    if len(parts) == 2 and parts[0] == "sqlite" and parts[1] in _CODEX_CATALOG_FILES:
        return Kind.LIST
    return Kind.FILE if len(parts) > 1 and parts[0] == "sessions" and parts[-1].startswith("rollout-") else None


def _antigravity_brain(parts: tuple[str, ...]) -> Optional[Kind]:
    return Kind.FILE if parts[1:] == antigravity.TRANSCRIPT.parts else None


def _named(*names: str) -> Rule:
    """The app's list, when the folder's own entry has one of ``names``."""
    return lambda parts: Kind.LIST if len(parts) == 1 and parts[0] in names else None


def _cursor_chat(parts: tuple[str, ...]) -> Optional[Kind]:
    return Kind.LIST if len(parts) == 3 and parts[2] in (*_store(cursor.STORE), "meta.json") else None


class AppFiles:
    """The apps' folders on this computer, and what each file in them is."""

    def __init__(self, *, claude_homes: list[Path], claude_apps: list[Path], dsh_home: Path, codex_home: Path,
                 antigravity_homes: list[Path], cursor_homes: list[Path], hermes_homes: list[Path]) -> None:
        editors = [home / cursor.EDITOR_DB for home in cursor_homes]
        rules: list[tuple[Path, str, Rule]] = [
            *((home / "projects", CLAUDE_CODE, _claude_transcript) for home in claude_homes),
            *((home / "sessions", CLAUDE_CODE, _claude_registry) for home in claude_homes),
            *((folder / "claude-code-sessions", CLAUDE_CODE, _claude_app) for folder in claude_apps),
            (dsh_home, DEEPSEEK_HARNESS, _deepseek),
            (codex_home, CODEX, _codex),
            *((home / "brain", ANTIGRAVITY, _antigravity_brain) for home in antigravity_homes),
            *((home, ANTIGRAVITY, _named(*_store(_ANTIGRAVITY_LIST))) for home in antigravity_homes),
            *((db.parent, CURSOR, _named(*_store(db.name))) for db in editors),
            *((home / "chats", CURSOR, _cursor_chat) for home in cursor_homes),
            *((home, HERMES, _named(*_store("state.db"))) for home in hermes_homes),
        ]
        # A change is told by its real path, which a link on the way (/var, a moved ~/.codex)
        # makes another than the one the app's folder is known by.
        self._rules: list[tuple[str, str, str, Rule]] = []
        for folder, agent, rule in rules:
            given = os.path.normpath(str(folder))
            for prefix in dict.fromkeys((given, os.path.normpath(os.path.realpath(folder)))):
                self._rules.append((os.path.normcase(prefix) + os.sep, given, agent, rule))
        # A folder inside another (a Hermes profile in Hermes's own) is asked first.
        self._rules.sort(key=lambda entry: len(entry[0]), reverse=True)
        #: The databases an app holds open while it runs. macOS tells of a write to a file
        #: held open only once it is closed, so these are looked at, not waited for.
        self.held: list[Path] = [Path(name) for store in (
            *(home / _ANTIGRAVITY_LIST for home in antigravity_homes), *editors,
            *(home / "state.db" for home in hermes_homes)) for name in _store(str(store))]

    def of(self, path: str) -> Optional[tuple[str, Kind, str]]:
        """(the app, what the file is, its path under the folder as the app's is known),
        None for a file that says nothing of any conversation."""
        norm = os.path.normpath(path)
        norm_cmp = os.path.normcase(norm)
        for prefix_cmp, given, agent, rule in self._rules:
            if norm_cmp.startswith(prefix_cmp):
                rel = norm[len(prefix_cmp):]
                rel_cmp = norm_cmp[len(prefix_cmp):]
                kind = rule(tuple(rel_cmp.split(os.sep)))
                if kind is not None:
                    return agent, kind, os.path.join(given, rel)
        return None


__all__ = ["AppFiles", "Kind"]
