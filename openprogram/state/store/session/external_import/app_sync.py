"""Keep the Claude app's, DeepSeek Harness's, Antigravity's, Cursor's and Hermes's conversations in OpenProgram.

The conversations of the Claude app's Code tab (its session list,
``claude-code-sessions/**/local_*.json``, each naming a Claude Code
transcript) and of the DeepSeek Harness app (``deepseek_harness``) are
OpenProgram conversations too, mixed with its own: each becomes a session
whose ``source`` names the app, and turns made in the app later are
appended to it, after whatever was said here since. A DeepSeek Harness
or Claude conversation goes on in its own session, on that agent's engine
(``runtime.harnesses.deepseek``, ``runtime.harnesses.claude_code``),
whose record of the session is written here; the turns the engine ran are
known by their ids (``own_turns``) and not written twice. Conversations
started with ``claude`` in a terminal come in too. Antigravity's (the app's
and ``agy``'s, ``antigravity``), ``cursor-agent``'s (``cursor``) and Hermes
Agent's (``hermes``) go on in their agent too (``runtime.harnesses.antigravity``,
``.cursor``, ``.hermes``); the Cursor editor's agent chats come in and go on in
OpenProgram's own, since ``cursor-agent`` cannot resume them. Cursor and
Hermes keep many conversations in one
database, listed again only when it changed (``_listed``). Codex has its own
two-way sync (``codex_sync``).

A conversation is read again only when the app records newer activity;
an archived one is left out. One imported by hand earlier
(``openprogram sessions import``) is the one the app's new turns go to.

What one lists is here; how it is read and written, for every app alike, is
in ``bring``.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from openprogram.state.files.unchanged import Unchanged

from . import antigravity, bring, claude_code, claude_copies, cursor, deepseek_harness, hermes
from .bring import Item, _mtime
from .claude_live import transcripts as live_transcripts
from .model import ANTIGRAVITY, CLAUDE_CODE, CURSOR, DEEPSEEK_HARNESS, HERMES, ExternalSession


def claude_app_dirs() -> list[Path]:
    """Every Claude desktop app data folder on this machine (classic, 3p, Windows MSIX,
    and macOS isolated), newest-active set first."""
    if os.environ.get("CLAUDE_APP_DIR"):
        return [Path(os.environ["CLAUDE_APP_DIR"])]
    from openprogram.state.facts import model as model_facts

    found = model_facts.claude_app_dirs()
    if found:
        return found
    if sys.platform == "darwin":
        return [Path.home() / "Library" / "Application Support" / "Claude"]
    if sys.platform == "win32":
        return [Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Claude"]
    return [Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Claude"]


def claude_app_dir() -> Path:
    """Where the Claude desktop app keeps its data, and its Claude Code builds:
    ``CLAUDE_APP_DIR``, else ~/Library/Application Support/Claude, %APPDATA%\\Claude on
    Windows (or its MSIX package's LocalCache\\Roaming\\Claude), ~/.config/Claude on Linux."""
    return claude_app_dirs()[0]


@dataclass(frozen=True, slots=True)
class _AppMeta:
    """Only the scalar fields ``_claude_items`` uses from a Claude Desktop ``local_*.json`` file."""

    cli_id: str
    last_activity: float
    archived: bool
    title: str
    model: str
    cwd: Optional[str]
    effort: str = ""


def _read_app_meta(path: Path) -> Optional[_AppMeta]:
    try:
        meta = json.loads(path.read_bytes())
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(meta, dict) or not meta.get("cliSessionId"):
        return None
    try:
        last_activity = float(meta.get("lastActivityAt") or 0) / 1000
    except (TypeError, ValueError):
        last_activity = 0.0
    cwd = meta.get("cwd")
    return _AppMeta(
        cli_id=str(meta["cliSessionId"]),
        last_activity=last_activity,
        archived=bool(meta.get("isArchived")),
        title=str(meta.get("title") or ""),
        model=str(meta.get("model") or ""),
        cwd=cwd if isinstance(cwd, str) else None,
        effort=str(meta.get("effort") or meta.get("effortLevel") or ""),
    )


#: One conversation of the Claude app, as its list file says.
_app_meta = Unchanged(_read_app_meta)


def _claude_items(app_dir: Path | list[Path], transcripts: dict[str, Path], archived: set[str]) -> list[Item]:
    dirs = [Path(app_dir)] if isinstance(app_dir, (str, Path)) else [Path(p) for p in app_dir]
    best: dict[str, tuple[float, _AppMeta]] = {}
    for folder in dirs:
        for meta_path in (folder / "claude-code-sessions").glob("*/*/local_*.json"):
            try:
                meta = _app_meta(meta_path)
            except OSError:
                continue
            if meta is None:
                continue
            cli_id = meta.cli_id
            recency = max(meta.last_activity, _mtime(meta_path))
            known = best.get(cli_id)
            if known is None or recency > known[0]:
                best[cli_id] = (recency, meta)
    items = []
    for cli_id, (_recency, meta) in best.items():
        if meta.archived:
            archived.add(cli_id)
            continue
        transcript = transcripts.get(cli_id)
        if transcript is None:
            continue
        title = meta.title
        model = meta.model
        effort = meta.effort

        def listed(session, title=title, model=model, effort=effort, cwd=meta.cwd) -> ExternalSession:
            if title:
                session.title = title
                session.title_is_fallback = False
            session.cwd = session.cwd or cwd
            session.model = session.model or model
            session.thinking_effort = session.thinking_effort or effort
            return session

        def read(path=transcript, listed=listed) -> ExternalSession:
            return listed(claude_code.parse(path))

        def read_in_parts(characters, path=transcript, listed=listed) -> Iterator[ExternalSession]:
            return map(listed, claude_code.parse_parts(path, characters))

        def grown(position, path=transcript, model=model, effort=effort):
            news = live_transcripts.read(path, position)
            if news is not None:
                news.model = news.model or model
                news.thinking_effort = news.thinking_effort or effort
            return news

        # The app moves ``lastActivityAt`` when a turn starts; the transcript is written all through it.
        updated = max(meta.last_activity, _mtime(transcript))
        items.append(Item(CLAUDE_CODE, cli_id, title, meta.cwd, updated, read, transcript, transcript,
                          read_in_parts=read_in_parts, grown=grown, model=model, thinking_effort=effort))
    return items


def _deepseek_items(home: Path) -> list[Item]:
    return [Item(DEEPSEEK_HARNESS, c.id, "", c.cwd, c.updated_at, lambda c=c: deepseek_harness.parse(c),
                 log=c.path, activity=lambda c=c: deepseek_harness.activity(c.path))
            for c in deepseek_harness.conversations(home)]


def _antigravity_extra_logs(c: antigravity.Conversation) -> tuple[Path, ...]:
    extras = [sub.path for sub in c.subagents if not sub.row_only]
    if not c.row_only and c.database.is_file():
        extras.append(c.database)
    return tuple(extras)


def _antigravity_items(homes: Optional[list[Path]]) -> list[Item]:
    return [Item(ANTIGRAVITY, c.id, c.title, c.cwd, c.updated_at, lambda c=c: antigravity.parse(c),
                 log=c.path, activity=lambda c=c: antigravity.activity(c),
                 extra_logs=_antigravity_extra_logs(c),
                 title_is_fallback=c.title_is_fallback)
            for c in antigravity.conversations(homes)]


#: Each store-backed app's list when last read, by what its stores' files said then.
_lists: dict[str, tuple[tuple, list]] = {}


def _listed(name: str, homes: list[Path], stores: list[Path], read: Callable[[], list]) -> list:
    """``read()``, unless none of ``stores`` (and their logs) changed since it last ran."""
    def stat(p: Path):
        try:
            st = p.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size
    stamp = (tuple(map(str, homes)), tuple((stat(p), stat(Path(f"{p}-wal"))) for p in stores))
    known = _lists.get(name)
    if known is None or known[0] != stamp:
        known = (stamp, read())
        _lists[name] = known
    return known[1]


def _cursor_items(homes: Optional[list[Path]]) -> list[Item]:
    homes = [Path(h) for h in (cursor.default_homes() if homes is None else homes)]
    stores = [h / cursor.EDITOR_DB for h in homes] + [p for h in homes for p in (h / "chats").glob(f"*/*/{cursor.STORE}")]
    found = _listed("cursor", homes, stores, lambda: cursor.conversations(homes))
    return [Item(CURSOR, c.id, c.title, c.cwd, c.updated_at, lambda c=c: cursor.parse(c),
                 log=c.path, extra_logs=(Path(f"{c.path}-wal"),),
                 activity=lambda c=c: cursor.activity(c), engine=not c.in_editor,
                 shared_log=c.in_editor)
            for c in found]


def _hermes_items(homes: Optional[list[Path]]) -> list[Item]:
    homes = [Path(h) for h in (hermes.default_homes() if homes is None else homes)]
    found = _listed("hermes", homes, [h / "state.db" for h in homes], lambda: hermes.conversations(homes))
    return [Item(HERMES, c.id, c.title, c.cwd, c.updated_at, lambda c=c: hermes.parse(c),
                 log=c.path, extra_logs=(Path(f"{c.path}-wal"),),
                 activity=lambda c=c: hermes.activity(c), shared_log=True)
            for c in found]


def _read_entrypoint(path: Path) -> Optional[str]:
    stem = path.stem
    with open(path, "rb", buffering=65536) as fh:
        for _ in range(200):
            head = fh.readline(claude_code._PEEK_BYTES)
            if not head:
                break
            if head.endswith(b"\n"):
                raw = head
            else:
                if len(head) == claude_code._PEEK_BYTES:
                    if claude_code._peek_record_type(head) in claude_code._IGNORED_PARSE_TYPES:
                        _, ended = claude_code._discard_line_tail(fh)
                        if not ended:
                            break
                        continue
                rest = fh.readline()
                raw = head + rest if rest else head
            found = claude_code._extract_entrypoint(raw, stem)
            if found:
                return found
    return None


#: A transcript's ``entrypoint``, by path: once written it never changes.
_entrypoints: dict[str, str] = {}
#: One not written yet is looked for again when the transcript grew.
_look_for_entrypoint = Unchanged(_read_entrypoint)


def _entrypoint(path: Path) -> Optional[str]:
    """The ``entrypoint`` of the session's own records: a fork's copied records carry its parent's."""
    key = str(path)
    if key not in _entrypoints:
        try:
            found = _look_for_entrypoint(path)
        except OSError:
            return None
        if found is None:
            return None
        _entrypoints[key] = found
    return _entrypoints[key]


def _claude_cli_items(transcripts: dict[str, Path], listed: set[str], archived: set[str] = frozenset()) -> list[Item]:
    """Conversations started in a terminal with ``claude``: their transcripts say ``cli``.

    Those run through the Agent SDK or ``claude -p`` (other programs' and this
    engine's own) are left out, as Codex's ``exec`` threads are, and so are the
    Claude app's own (``listed``), archived ones (``archived``) too. A copy of
    a conversation (``claude_copies``: a fork or a background move that went
    no further) is left out too: the conversation it copies is listed."""
    terminal = [path for stem, path in transcripts.items()
                if stem not in listed and stem not in archived and _entrypoint(path) == "cli"]
    kept = [transcripts[stem] for stem in listed if stem in transcripts]
    copies = claude_copies.copies(terminal, kept)
    found = []
    for path in terminal:
        if path in copies:
            continue
        try:
            updated = path.stat().st_mtime
        except OSError:
            continue
        found.append(Item(CLAUDE_CODE, path.stem, "", None, updated, lambda path=path: claude_code.parse(path), path, path,
                          read_in_parts=lambda characters, path=path: claude_code.parse_parts(path, characters),
                          grown=lambda position, path=path: live_transcripts.read(path, position)))
    return found


#: The Claude app's archived conversations as the last listing (``items``) found them.
#: Replaced atomically with a new ``frozenset`` so watcher threads never see a cleared set.
claude_archived: frozenset[str] = frozenset()


#: The apps whose conversations are listed here, in the order they are.
APPS = (CLAUDE_CODE, DEEPSEEK_HARNESS, ANTIGRAVITY, CURSOR, HERMES)


def listing(agent: str, *, claude_app: Optional[Path | list[Path]] = None, claude_homes: Optional[list[Path]] = None,
            dsh_home: Optional[Path] = None, antigravity_homes: Optional[list[Path]] = None,
            cursor_homes: Optional[list[Path]] = None, hermes_homes: Optional[list[Path]] = None) -> list[Item]:
    """Every conversation one app lists. Claude Code's come from every config folder
    (``claude_code.default_homes``); a session id in two of them is one, its newest file."""
    if agent == CLAUDE_CODE:
        global claude_archived
        transcripts = claude_code.transcripts(None if claude_homes is None else [Path(h) for h in claude_homes])
        archived: set[str] = set()
        app_dirs: Path | list[Path] = claude_app_dirs() if claude_app is None else claude_app
        found = _claude_items(app_dirs, transcripts, archived)
        claude_archived = frozenset(archived)
        return found + _claude_cli_items(transcripts, {item.id for item in found}, archived)
    if agent == DEEPSEEK_HARNESS:
        return _deepseek_items(Path(dsh_home or deepseek_harness.default_home()))
    if agent == ANTIGRAVITY:
        return _antigravity_items(antigravity_homes)
    if agent == CURSOR:
        return _cursor_items(cursor_homes)
    return _hermes_items(hermes_homes)


def items(**homes: Any) -> list[Item]:
    """Every conversation the apps list, from the folders :func:`listing` takes."""
    return [item for agent in APPS for item in listing(agent, **homes)]


def may_be_listed_now(transcript: Path) -> bool:
    """Whether a Claude Code transcript left out of the last listing can be in the next, its
    file having grown: one started in a terminal, which was a copy until it went on."""
    return transcript.stem not in claude_archived and _entrypoint(transcript) == "cli"


def sync(*, found: Optional[list[Item]] = None, **how: Any) -> list[dict[str, Any]]:
    """Bring every changed conversation of these apps in (``bring.sync``)."""
    return bring.sync(items() if found is None else found, **how)
