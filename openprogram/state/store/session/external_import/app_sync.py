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
an archived one is left out. The import ledger is shared with
``openprogram sessions import``, so a conversation imported by hand
earlier is the one the app's new turns go to.

``sync`` reads each conversation it needs, or takes what ``read_item`` read
before (``reading``); every decision and every write is made here, under the
ledger's lock.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from openprogram.host._platform import stopping
from openprogram.state.files.unchanged import Unchanged

from . import _fast_json

from . import antigravity, claude_code, claude_copies, cursor, deepseek_harness, hermes
from .codex_sync import REPAIRED, REPAIRS_PER_SYNC, _after, _clean_once, _deleted_here, _place_once, _project_of, _repair_from_transcript, _retitle, _unwrap_once, _tip, _write_records, needs_repair, thread_records, threads_here
from .ledger import locked, session_id_for
from .model import AGENT_LABELS, ANTIGRAVITY, CLAUDE_CODE, CURSOR, DEEPSEEK_HARNESS, HERMES, Activity, ExternalSession
from .passing import Passing
from .reading import Reading, Wanted, entry_state, in_parts, timed
from .sanitize import remove_secret_values, remove_secrets
from .writer import node_prefix, reply_id, user_id, write_turns

_log = logging.getLogger(__name__)

#: The engine each app's conversations go on in: (provider, harness setting).
ENGINES = {
    DEEPSEEK_HARNESS: ("deepseek-harness", "deepseek-harness"),
    CLAUDE_CODE: ("claude-code-harness", "claude-code"),
    ANTIGRAVITY: ("antigravity-harness", "antigravity"),
    HERMES: ("hermes-harness", "hermes"),
    CURSOR: ("cursor-harness", "cursor"),
}
#: The agents whose conversation an engine started here is followed here: the turns made in
#: its app later come to the conversation that started it (Claude Code's forks start with
#: copies of their parent's turns, so a conversation one started is not read).
FOLLOWED = (DEEPSEEK_HARNESS, ANTIGRAVITY, HERMES, CURSOR)


@dataclass
class Item:
    """One conversation an app lists."""
    agent: str
    id: str
    title: str
    cwd: Optional[str]
    updated_at: float
    read: Callable[[], ExternalSession]
    #: The Claude Code transcript, read as it grows (``claude_live``); None for another app.
    transcript: Optional[Path] = None
    #: The file the app writes as a turn goes, looked at often while it is written.
    log: Optional[Path] = None
    #: What the conversation is doing in its app now, for an app other than Claude.
    activity: Optional[Callable[[], Optional[Activity]]] = None
    #: Whether it can go on in its agent's engine here (a Cursor editor chat cannot).
    engine: bool = True
    #: Additional transcript files (such as Antigravity subagents) watched while hot.
    extra_logs: tuple[Path, ...] = ()
    #: ``log`` is a database that holds the app's other conversations too: a write to it
    #: is this one's only when ``updated_at`` moved with it, or while this one runs.
    shared_log: bool = False
    #: What it said when it was read before ``sync`` (``read_item``); None: ``sync`` reads it.
    #: ``read`` then gives that reading's turns, or raises ``Wanted`` when one is not whole.
    reading: Optional[Reading] = None
    #: ``read`` for a long conversation, a part at a time (``reading.in_parts``), where its app's
    #: reader can do that without holding all of it.
    read_in_parts: Optional[Callable[[int], Iterator[ExternalSession]]] = None

    def parts(self, characters: Optional[int]) -> Iterator[ExternalSession]:
        """What ``read`` gives, up to where each ``characters`` or so end, at last whole."""
        if characters is None:
            yield self.read()
        elif self.read_in_parts is not None:
            yield from self.read_in_parts(characters)
        else:
            yield from in_parts(self.read(), characters)

    def take_written(self) -> None:
        """Count its files' newest write as when it last moved, as a new listing would."""
        if self.log is not None and not self.shared_log:
            self.updated_at = max(self.updated_at, *(_mtime(path) for path in (self.log, *self.extra_logs)))


def _provider(item: Item) -> Optional[str]:
    """The engine provider a conversation goes on in here; None when it has none."""
    return ENGINES[item.agent][0] if item.agent in ENGINES and item.engine else None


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


def _read_app_meta(path: Path) -> Optional[dict[str, Any]]:
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return meta if isinstance(meta, dict) and meta.get("cliSessionId") else None


#: One conversation of the Claude app, as its list file says.
_app_meta = Unchanged(_read_app_meta)


def _claude_items(app_dir: Path | list[Path], transcripts: dict[str, Path], archived: set[str]) -> list[Item]:
    dirs = [Path(app_dir)] if isinstance(app_dir, (str, Path)) else [Path(p) for p in app_dir]
    best: dict[str, tuple[float, dict[str, Any]]] = {}
    for folder in dirs:
        for meta_path in (folder / "claude-code-sessions").glob("*/*/local_*.json"):
            try:
                meta = _app_meta(meta_path)
            except OSError:
                continue
            if meta is None:
                continue
            cli_id = str(meta["cliSessionId"])
            recency = max(float(meta.get("lastActivityAt") or 0) / 1000, _mtime(meta_path))
            known = best.get(cli_id)
            if known is None or recency > known[0]:
                best[cli_id] = (recency, meta)
    items = []
    for cli_id, (_recency, meta) in best.items():
        if meta.get("isArchived"):
            archived.add(cli_id)
            continue
        transcript = transcripts.get(cli_id)
        if transcript is None:
            continue
        title = str(meta.get("title") or "")
        model = str(meta.get("model") or "")

        def listed(session, title=title, model=model, cwd=meta.get("cwd")) -> ExternalSession:  # noqa: B008 - binds this row's cwd on purpose
            session.title = title or session.title
            session.cwd = session.cwd or cwd
            session.model = session.model or model
            return session

        def read(path=transcript, listed=listed) -> ExternalSession:
            return listed(claude_code.parse(path))

        def read_in_parts(characters, path=transcript, listed=listed) -> Iterator[ExternalSession]:
            return map(listed, claude_code.parse_parts(path, characters))

        # The app moves ``lastActivityAt`` when a turn starts; the transcript is written all through it.
        updated = max(float(meta.get("lastActivityAt") or 0) / 1000, _mtime(transcript))
        items.append(Item(CLAUDE_CODE, cli_id, title, meta.get("cwd"), updated, read, transcript, transcript,
                          read_in_parts=read_in_parts))
    return items


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _file_stamp(item: Item, running: bool = False) -> Optional[list]:
    """Current file identity, change time, modification time and size snapshots of an item's live log files; None for one
    in a database it shares (``shared_log``), unless it is ``running``."""
    if item.shared_log and not running:
        return None
    paths = [p for p in (item.log, *item.extra_logs) if p is not None]
    if not paths:
        return None
    stamp: list = []
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            stamp.append([str(path), None, None, None, None])
        else:
            stamp.append([str(path), st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino])
    return stamp


def _deepseek_items(home: Path) -> list[Item]:
    return [Item(DEEPSEEK_HARNESS, c.id, "", c.cwd, c.updated_at, lambda c=c: deepseek_harness.parse(c),
                 log=c.path, activity=lambda c=c: deepseek_harness.activity(c.path))
            for c in deepseek_harness.conversations(home)]


def _antigravity_items(homes: Optional[list[Path]]) -> list[Item]:
    return [Item(ANTIGRAVITY, c.id, c.title, c.cwd, c.updated_at, lambda c=c: antigravity.parse(c),
                 log=c.path, activity=lambda c=c: antigravity.activity(c),
                 extra_logs=tuple(sub.path for sub in c.subagents if not sub.row_only))
            for c in antigravity.conversations(homes)]


def _wal(path: Path) -> Path:
    """The file a write to an SQLite store moves: its write-ahead log, when it keeps one."""
    wal = Path(f"{path}-wal")
    return wal if wal.exists() else path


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
                 log=_wal(c.path), activity=lambda c=c: cursor.activity(c), engine=not c.in_editor,
                 shared_log=c.in_editor)
            for c in found]


def _hermes_items(homes: Optional[list[Path]]) -> list[Item]:
    homes = [Path(h) for h in (hermes.default_homes() if homes is None else homes)]
    found = _listed("hermes", homes, [h / "state.db" for h in homes], lambda: hermes.conversations(homes))
    return [Item(HERMES, c.id, c.title, c.cwd, c.updated_at, lambda c=c: hermes.parse(c),
                 log=_wal(c.path), activity=lambda c=c: hermes.activity(c), shared_log=True)
            for c in found]


def _read_entrypoint(path: Path) -> Optional[str]:
    with open(path, "rb") as fh:
        for _, line in zip(range(200), fh):
            try:
                record = _fast_json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if (isinstance(record, dict) and record.get("entrypoint")
                    and record.get("sessionId", path.stem) == path.stem):
                return str(record["entrypoint"])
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
                          read_in_parts=lambda characters, path=path: claude_code.parse_parts(path, characters)))
    return found


#: The Claude app's archived conversations as the last listing (``items``) found them.
claude_archived: set[str] = set()


#: The apps whose conversations are listed here, in the order they are.
APPS = (CLAUDE_CODE, DEEPSEEK_HARNESS, ANTIGRAVITY, CURSOR, HERMES)


def listing(agent: str, *, claude_app: Optional[Path | list[Path]] = None, claude_homes: Optional[list[Path]] = None,
            dsh_home: Optional[Path] = None, antigravity_homes: Optional[list[Path]] = None,
            cursor_homes: Optional[list[Path]] = None, hermes_homes: Optional[list[Path]] = None) -> list[Item]:
    """Every conversation one app lists. Claude Code's come from every config folder
    (``claude_code.default_homes``); a session id in two of them is one, its newest file."""
    if agent == CLAUDE_CODE:
        transcripts = claude_code.transcripts(None if claude_homes is None else [Path(h) for h in claude_homes])
        archived = claude_archived
        archived.clear()
        app_dirs: Path | list[Path] = claude_app_dirs() if claude_app is None else claude_app
        found = _claude_items(app_dirs, transcripts, archived)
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


def _create(store, item: Item, session: ExternalSession, agent_id: str, open_turn: bool = False,
            *, session_id: Optional[str] = None) -> str:
    """Make the conversation ``session_id`` (``ledger.session_id_for``) from ``session``.

    Made again after a pass ended before recording it, it is the same
    conversation: its turns are written by id, over what was written."""
    session_id = session_id or session_id_for(item.agent, item.id)
    fields: dict[str, Any] = {"imported_from": {
        "agent": item.agent, "source_id": item.id, "path": str(session.path),
        "cwd": session.cwd, "imported_at": time.time(), "title": session.title or "",
    }}
    project_id, settled = _project_of(session.cwd)
    fields["imported_from"].update(placed=settled, **REPAIRED)  # written as typed, with its pictures
    if project_id:
        fields["project_id"] = project_id
    store.create_session(session_id, agent_id, title=session.title or AGENT_LABELS[item.agent],
                         source=item.agent, created_at=session.started_at or time.time(), **fields)
    last = write_turns(store, session_id, session,
                       open_turn=len(session.turns) - 1 if open_turn else None)
    if last:
        store.set_head(session_id, last)
        if _provider(item):
            _link(store, session_id, item, session, last)
    store.update_session(session_id, updated_at=item.updated_at or session.updated_at or time.time())
    return session_id


def _model_ref(session: ExternalSession) -> Optional[str]:
    if not session.model:
        return None
    return f"{session.model_provider}:{session.model}" if session.model_provider else session.model


def _link(store, session_id: str, item: Item, session: ExternalSession, tip: str) -> None:
    """Run the conversation on its agent's engine, in the agent's own session."""
    provider, harness = ENGINES[item.agent]
    values: dict[str, Any] = {"provider_override": provider, "harness": harness}
    model = _model_ref(session)
    if model:
        values["model_override"] = model
    store.update_branch_config(session_id, None, values)
    _write_records(store, session_id, item.id, None, tip, provider=provider)


def _unlinked(row: dict, item: Item) -> bool:
    provider = _provider(item)
    return provider is not None and not ((row.get("harness_threads") or {}).get(provider))


#: The branch settings a switch back to OpenProgram puts back (as the Harness chip keeps them).
_RETURN_FIELDS = ("provider_override", "model_override", "thinking_effort")


def _link_existing(store, session_id: str, item: Item, row: dict, entry: dict) -> None:
    """Put a conversation synced before its agent had an engine on that engine.

    Its session has seen the last turn synced from the app, not what was
    said here since: the engine hands it those."""
    from openprogram.state.store.session.branch_config import config_for_branch
    provider, harness = ENGINES[item.agent]
    current = config_for_branch(row, row.get("active_branch_id"))
    values: dict[str, Any] = {"provider_override": provider, "harness": harness,
                              "model_override": _model_ref(item.read()), "thinking_effort": None}
    if not current.get("harness"):
        values["harness_return"] = {key: current.get(key) for key in _RETURN_FIELDS}
    store.update_branch_config(session_id, None, values)
    tip = entry.get("last_node_id") or row.get("head_id")
    if tip:
        _write_records(store, session_id, item.id, None, tip, provider=provider)


def _turn_own_key(turn: Any) -> Optional[str]:
    key = getattr(turn, "turn_id", None) or getattr(turn, "key", None)
    return str(key) if key else None


def _own_turns(store, session_id: str, item: Item, row: Optional[dict] = None) -> set[str]:
    """External turn keys created by OpenProgram's own engine turns on ``session_id``."""
    provider = _provider(item)
    if not provider:
        return set()
    meta = row if row is not None else (_session_meta(store, session_id) or {})
    records = thread_records(meta, item.id, provider=provider)
    return {str(t) for r in records for t in (r.get("own_turns") or []) if t}


def _common_written(store, session_id: str, item: Item, session: ExternalSession,
                    last: int) -> tuple[Optional[int], int, bool]:
    """Deepest stored user node whose turn is still in ``session.turns``, and whether any later
    stored turns were rewound (as opposed to skipped Claude interruption notes or OpenProgram's
    own native turns)."""
    prefix = node_prefix(item.agent, item.id)
    own = _own_turns(store, session_id, item)
    index_of = {turn.fingerprint(): k for k, turn in enumerate(session.turns)}
    rewound = False
    missing_slots = 0
    for node in range(last, -1, -1):
        found = store.get_messages_by_id(session_id, [user_id(prefix, node)])
        if not found:
            # OpenProgram stores its own harness turns under native message IDs
            # rather than ``user_id(prefix, node)``.
            missing_slots += 1
            continue
        written = found[0]
        index = index_of.get(written.get("import_fingerprint"))
        if index is not None:
            found_idx = index
            if own:
                while (
                    found_idx + 1 < len(session.turns)
                    and (_turn_own_key(session.turns[found_idx + 1]) in own)
                ):
                    found_idx += 1
            if (found_idx - index) < missing_slots:
                rewound = True
            return node, found_idx, rewound
        if not str(written.get("content") or "").startswith(claude_code.INTERRUPTED):
            rewound = True
    found_idx = -1
    if own:
        while (
            found_idx + 1 < len(session.turns)
            and (_turn_own_key(session.turns[found_idx + 1]) in own)
        ):
            found_idx += 1
    if (found_idx + 1) < missing_slots:
        rewound = True
    return None, found_idx, (True if found_idx < 0 else rewound)


def _resolve_rewind_branch_after(
    store,
    session_id: str,
    item: Item,
    session: ExternalSession,
    common_node: Optional[int],
    found: int,
    last: int,
    tip: Optional[str],
) -> str:
    """Resolve the stored node immediately preceding an external rewind.

    Accounts for OpenProgram's own native turns that sit after ``common_node``
    and remain present in ``session.turns[:found + 1]``.
    """
    prefix = node_prefix(item.agent, item.id)
    index_of = {turn.fingerprint(): k for k, turn in enumerate(session.turns)}
    anchor_reply: Optional[str] = None
    common_turn_idx = -1
    if common_node is not None:
        anchor_candidate = reply_id(prefix, common_node)
        if store.message_exists(session_id, anchor_candidate):
            anchor_reply = anchor_candidate
        common_rows = store.get_messages_by_id(session_id, [user_id(prefix, common_node)])
        if common_rows:
            matched = index_of.get(common_rows[0].get("import_fingerprint"))
            if matched is not None:
                common_turn_idx = matched

    surviving_own = max(0, found - common_turn_idx)
    if surviving_own == 0:
        return anchor_reply if anchor_reply is not None else "ROOT"

    # Walk forward on the stored branch from ``anchor_reply`` across
    # ``surviving_own`` non-import turns to locate the exact native reply node.
    row = _session_meta(store, session_id) or {}
    branch_tip = tip or row.get("head_id")
    if branch_tip and callable(getattr(store, "get_branch", None)):
        branch = store.get_branch(session_id, branch_tip) or []
        start_pos = 0
        if anchor_reply is not None:
            anchor_idx = next((i for i, m in enumerate(branch) if m.get("id") == anchor_reply), -1)
            start_pos = anchor_idx + 1 if anchor_idx >= 0 else len(branch)
        own_seen = 0
        last_own_node = anchor_reply
        i = start_pos
        while i < len(branch) and own_seen < surviving_own:
            msg = branch[i]
            if msg.get("role") == "user" and msg.get("source") != "import":
                own_seen += 1
                last_own_node = msg.get("id")
                if i + 1 < len(branch) and branch[i + 1].get("role") == "assistant":
                    last_own_node = branch[i + 1].get("id")
                    i += 2
                    continue
            i += 1
        if own_seen == surviving_own and last_own_node:
            return str(last_own_node)

    # Fallback: use the predecessor of the earliest rewound external user node.
    earliest_pred: Optional[str] = None
    for node in range(last, (common_node if common_node is not None else -1), -1):
        rows = store.get_messages_by_id(session_id, [user_id(prefix, node)])
        if not rows:
            continue
        written = rows[0]
        if index_of.get(written.get("import_fingerprint")) is None and not str(
            written.get("content") or ""
        ).startswith(claude_code.INTERRUPTED):
            pred = written.get("predecessor")
            if isinstance(pred, str) and pred:
                earliest_pred = pred
    if earliest_pred:
        return earliest_pred
    return anchor_reply if anchor_reply is not None else "ROOT"


from .engine_turns import Busy as _Busy  # noqa: E402 - an engine turn started after the reading


class _Whole(Exception):
    """A turn to write was read as a stub (``Turn.stub``): the transcript is read whole."""


def _append(store, session_id: str, item: Item, session: ExternalSession, entry: dict,
            since: int = 0, open_turn: bool = False,
            refreshed: Optional[list[bool]] = None) -> int:
    """Write the turns the app added since the last sync; how many. ``since`` is how many
    engine turns had started in the agent session when it was read (``engine_turns.started``).
    ``open_turn``: the last turn is still being answered in the app, and is written running."""
    done = int(entry.get("turns") or 0)
    offset = int(entry.get("offset") or 0)
    branch_after: Optional[str] = None
    if done and (done > len(session.turns)
                 or session.turns[done - 1].fingerprint() != entry.get("last_fingerprint")):
        # Either earlier turns were skipped interruption notes or the external app rewound.
        last = done - 1 + offset
        common_node, found, rewound = _common_written(store, session_id, item, session, last)
        prefix = node_prefix(item.agent, item.id)
        if rewound:
            if found + 1 >= len(session.turns):
                return -1  # pure truncation with no new turns yet: what is here stays as it is
            offset = (last - found) if found >= 0 else (last + 1)
            while store.message_exists(session_id, user_id(prefix, found + 1 + offset)):
                offset += 1
            done = found + 1
            rerun = False
            row_for_tip = _session_meta(store, session_id) or {}
            prov_for_tip = _provider(item)
            recs_for_tip = thread_records(row_for_tip, item.id, provider=prov_for_tip) if prov_for_tip else []
            cur_tip = _tip(recs_for_tip, entry.get("last_node_id"))
            branch_after = _resolve_rewind_branch_after(
                store, session_id, item, session, common_node, found, last, cur_tip
            )
        else:
            if common_node is None and found < 0:
                return -1
            # New turns are numbered after every node written, the notes' too. The last turn
            # written may still have been running then, unless it was a note skipped here.
            offset = last - found
            done = found + 1
            rerun = common_node == last
    else:
        rerun = True
    entry["offset"] = offset
    row = _session_meta(store, session_id) or {}
    if _retitle(store, session_id, row, session) and refreshed is not None:
        refreshed.append(True)
    tip = entry.get("last_node_id")
    provider = _provider(item)
    records = thread_records(row, item.id, provider=provider) if provider else []
    tip = _tip(records, tip)
    own = _own_turns(store, session_id, item, row=row)
    # After what the conversation shows now: when it went on here, the app's new turns
    # follow that; when another branch is shown, they follow the thread's own.
    after, on_head = _after(store, session_id, row, tip)

    shown: Optional[list[str]] = None

    def engine_ran(turn) -> bool:
        nonlocal shown
        turn_key = _turn_own_key(turn)
        if own and turn_key and turn_key in own:
            return True
        if not records or turn.blocks or turn.turn_id:
            return False
        if turn.stub:
            raise _Whole()  # its message is compared below
        # A message an engine here sent and stopped before any answer: DeepSeek Harness
        # names no id for it, but the conversation shows it already (after any handoff note).
        if shown is None:
            # Messages sent here, as the app's reading has them (secrets taken out).
            shown = [remove_secret_values(str(m.get("content") or "")).strip()
                     for m in store.get_branch(session_id, after)
                     if m.get("role") == "user" and m.get("source") != "import"] if after != "ROOT" else []
        text = turn.user_text.strip()
        for k, sent in enumerate(shown):
            if sent and (text == sent or text.endswith("\n\n" + sent)):
                del shown[k]  # one message sent here stands for one turn
                return True
        return False

    indices = [i for i in range(done, len(session.turns)) if not engine_ran(session.turns[i])]
    prefix = node_prefix(item.agent, item.id)
    # The last turn written may still have been running in the app then.
    # When another branch is shown, the thread's tip is its own last turn: rewritten in place.
    if rerun and done and tip == reply_id(prefix, done - 1 + offset) and (row.get("head_id") in (tip, None) or not on_head):
        tip_rows = store.get_messages_by_id(session_id, [tip]) if tip else []
        tip_interrupted = bool(tip_rows and tip_rows[0].get("status") == "interrupted")
        if (session.turns[done - 1].digest() != entry.get("last_digest")
                or bool(entry.get("open")) != (open_turn and done == len(session.turns))
                or tip_interrupted):
            indices.insert(0, done - 1)
    if not indices:
        return 0
    if any(session.turns[i].stub for i in indices):
        raise _Whole()
    # A turn written before keeps its place.
    from .engine_turns import unchanged
    # Written only if no engine turn started since the reading: one that did may be in it,
    # its ids not yet kept. No turn starts while this writes.
    from contextlib import nullcontext
    with (unchanged((provider, item.id), since) if provider else nullcontext(True)) as still:
        if not still:
            raise _Busy()
        predecessor = branch_after if branch_after is not None else after
        last = write_turns(store, session_id, session, indices=indices, predecessor=predecessor, offset=offset,
                           open_turn=len(session.turns) - 1 if open_turn else None)
        if not last:
            return 0
        if refreshed is not None:
            refreshed.append(True)
        if on_head:
            store.set_head(session_id, last)
        if last != tip and provider:
            # The session has these turns: the engine hands it only what follows.
            _write_records(store, session_id, item.id, tip, last, provider=provider)
        store.update_session(session_id, updated_at=item.updated_at or time.time())
    return len([i for i in indices if i >= done])


def _session_meta(store, session_id: str) -> Optional[dict[str, Any]]:
    read_meta = getattr(store, "get_session_meta", store.get_session)
    return read_meta(session_id)


def _running(item: Item) -> bool:
    """An engine turn is running in the conversation's agent session right now."""
    from .engine_turns import is_running
    provider = _provider(item)
    return provider is not None and is_running((provider, item.id))


def _engine_threads(store, agent: str) -> dict[str, str]:
    """Every agent session an engine ran a conversation in → the conversation here that holds it."""
    try:
        return threads_here(store, ENGINES[agent][0])
    except Exception:  # noqa: BLE001
        return {}


def _read(item: Item, entry: dict, alive: bool) -> ExternalSession:
    """The conversation as written so far: a Claude Code transcript already here is read
    only as it grew (``claude_live``), anything else whole."""
    if alive and item.transcript is not None and entry.get("turns"):
        from .claude_live import transcripts
        session = transcripts.read(item.transcript)
        if session is not None:
            # As ``item.read`` has them: the app's own title is not in the transcript.
            session.title = item.title or session.title
            session.cwd = session.cwd or item.cwd
            return session
    return item.read()


def _read_clean(item: Item, entry: dict, alive: bool) -> ExternalSession:
    """The conversation as written so far, secrets removed from the last turn written here
    and those after it; from every turn when that one is not found."""
    raw = _read(item, entry, alive)
    done = int(entry.get("turns") or 0) if alive else 0
    if 0 < done <= len(raw.turns) and raw.turns[done - 1].fingerprint() == entry.get("last_fingerprint"):
        return remove_secrets(raw, start=done - 1)
    return remove_secrets(raw)


def _read_whole(item: Item) -> ExternalSession:
    """Every turn of the conversation, secrets removed."""
    session = item.read()
    return session if item.reading is not None else remove_secrets(session)


def _at_rest(item: Item, entry: dict, alive: bool, stamp: Optional[list], open_now: bool) -> bool:
    """Whether the ledger has the conversation as its app says it stands: nothing of it is read."""
    stored = entry.get("file_stamp")
    moved = stamp is not None and stored is not None and stored != stamp
    return bool((alive or entry.get("empty")) and item.updated_at <= float(entry.get("last_message_at") or 0)
                and not moved and bool(entry.get("open")) == open_now)


def read_item(item: Item, entry: dict, *, live: bool = False, asked: bool = False, whole: bool = False) -> Reading:
    """``item`` read for a later ``sync``, without the ledger's lock.

    ``entry`` is its ledger entry (``{}`` for none), ``live`` and ``asked`` say whether the
    ``live`` and ``refresh`` given to ``sync`` name it. One that ``sync`` will leave as it is
    gets no text, and so does one an engine here is writing. ``whole``: ``sync`` answered
    ``wanted``, so every turn is read."""
    [reading] = read_parts(item, lambda: entry, live=live, asked=asked, whole=whole)
    return reading


def read_parts(item: Item, entry_of: Callable[[], dict], *, live: bool = False, asked: bool = False,
               whole: bool = False, characters: Optional[int] = None) -> Iterator[Reading]:
    """``item`` read as :func:`read_item` does, in readings of about ``characters`` of new text.

    The next one is made when it is asked for: the one before has been given to ``sync`` by then,
    and ``entry_of`` answers the ledger entry it left. Where that is not the entry of the turns
    given (they were not written), nothing more is read. ``whole`` is always one reading."""
    entry = entry_of()
    provider = _provider(item)
    # Taken before the file is opened: whatever moves after that, ``sync`` finds.
    reading = Reading(_file_stamp(item, live), 0, entry_state(entry))
    if provider:
        from .engine_turns import started
        reading.since = started((provider, item.id))
    session_id = entry.get("session_id")
    if not whole and (entry.get("deleted") or (entry.get("engine") and not session_id)
                      or (not asked and _at_rest(item, entry, bool(session_id), reading.stamp, live))):
        yield reading
        return
    if _running(item):
        yield reading
        return
    done = int(entry.get("turns") or 0) if session_id else 0
    try:
        session = remove_secrets(item.read()) if whole else _grown(item, entry)
        if session is not None:
            reading.carry(session)
            yield reading
            return
        given = max(0, done - 1)
        for session in item.parts(characters):
            follows = not done or (done <= len(session.turns)
                                   and session.turns[done - 1].fingerprint() == entry.get("last_fingerprint"))
            if session.more and (not follows or len(session.turns) <= done
                                 or not any(turn.blocks for turn in session.turns)):
                continue  # nothing new to give yet, or a rewind, which is told from the whole of it
            stubs = given if follows else 0
            reading.carry(remove_secrets(session, start=stubs), stubs=stubs)
            yield reading
            if not session.more:
                return
            given, last = len(session.turns), session.turns[-1].fingerprint()
            for turn in session.turns:
                turn.let_go()
            entry = entry_of()
            done = int(entry.get("turns") or 0)
            if done != given or entry.get("last_fingerprint") != last:
                return
            reading = Reading(reading.stamp, reading.since, entry_state(entry))
    except Exception as exc:  # noqa: BLE001 - ``sync`` reports it as it reports its own failures
        _log.debug("%s conversation %s not read", item.agent, item.id, exc_info=True)
        yield Reading(reading.stamp, reading.since, reading.seen, error=remove_secret_values(str(exc)))


def _grown(item: Item, entry: dict) -> Optional[ExternalSession]:
    """A Claude Code transcript already here as it grew (``claude_live``), cleaned of secrets
    from the last turn written on; None when more was added than is kept as it grows, or the
    conversation is to be read from the start."""
    if item.transcript is None or not entry.get("session_id") or not entry.get("turns"):
        return None
    session = _read_clean(item, entry, True)
    return None if any(turn.stub for turn in session.turns[max(0, int(entry["turns"]) - 1):]) else session


def sync(*, store=None, ledger_root: Optional[Path] = None, agent_id: Optional[str] = None,
         found: Optional[list[Item]] = None, settle: float = 0.0,
         live: Optional[dict[str | tuple[str, str], Any]] = None,
         refresh: Optional[set[tuple[str, str]]] = None,
         took: Optional[dict[tuple[str, str], float]] = None,
         passing: Optional[Passing] = None) -> list[dict[str, Any]]:
    """Bring every changed conversation in; one row per conversation that changed.

    ``live`` names the conversations being answered in their app now (by agent and source id, or by source id for legacy callers):
    the last turn of each is written running, and written again once it ends.
    One whose ``reading`` lacks text that is needed is left as it is, with the status
    ``wanted``: it is given again, read whole. ``took`` gets the CPU time of each. ``passing``: the caller's, when
    a conversation's parts come in several calls."""
    from .service import _default_agent_id, _default_store
    store = store or _default_store()
    found = items() if found is None else found
    results: list[dict[str, Any]] = []
    if not found:
        return results
    engine_threads: dict[str, dict[str, str]] = {}
    unwraps, pictures, names, cleans = [REPAIRS_PER_SYNC], [REPAIRS_PER_SYNC], [REPAIRS_PER_SYNC], [REPAIRS_PER_SYNC]
    from .app_removals import in_trash
    held = in_trash()
    # The pass is marked until the ledger is saved, after its last conversation.
    with stopping.items(), locked(ledger_root) as ledger:
        def session_of(item: Item) -> str:
            return (ledger.get(item.agent, item.id) or {}).get("session_id") or session_id_for(item.agent, item.id)

        let_go = (passing or Passing()).through(
            store, found, session_of, lambda item: bool(live and ((item.agent, item.id) in live or item.id in live)))
        for item in timed(let_go, took, lambda item: (item.agent, item.id)):
            if stopping.requested():
                break  # the worker is stopping; the next start goes on from here
            # One conversation is created, written and recorded in the ledger as a whole.
            stopping.working_on(f"importing {item.agent} conversation {item.id}")
            if f"{item.agent}:{item.id}" in held:
                continue  # in OpenProgram's trash: neither brought in nor followed until restored
            entry = ledger.get(item.agent, item.id) or {}
            reading, state = item.reading, entry_state(entry)
            session_id = entry.get("session_id")
            row = _session_meta(store, session_id) if session_id else None
            alive = row is not None
            if entry.get("deleted"):
                continue
            if not alive and not entry.get("engine") and _deleted_here(store, session_id):
                ledger.put(item.agent, item.id, {**entry, "deleted": True})
                continue
            if _provider(item) and not alive and (not entry or (entry.get("engine") and not session_id and item.agent in FOLLOWED)):
                # A session an engine started or forked here is that conversation's, not a new one:
                # turns made in the app later go to it, past those the engine ran.
                if item.agent not in engine_threads:
                    engine_threads[item.agent] = _engine_threads(store, item.agent)
                owner = engine_threads[item.agent].get(item.id)
                if owner and item.agent not in FOLLOWED:
                    # A Claude Code fork starts with copies of its parent's records, turns already
                    # here: its later turns are not read (its own app does not list it either).
                    ledger.put(item.agent, item.id, {"engine": True})
                    continue
                if owner:
                    entry = {"engine": True, "session_id": owner, "turns": 0}
                    ledger.put(item.agent, item.id, entry)  # known from now on, even once deleted
                    session_id = owner
                    row = _session_meta(store, owner)
                    alive = row is not None
            if entry.get("engine") and not alive:
                continue  # its conversation here was deleted: never brought back as a new one
            engine = {"engine": True, "session_id": session_id} if entry.get("engine") else {}
            placed = False
            if alive:
                placed = _place_once(store, session_id, row, item.cwd)
                if needs_repair(row, item.agent):
                    _unwrap_once(store, session_id, unwraps)
                    if item.agent == CLAUDE_CODE:
                        _clean_once(store, session_id, cleans)
                    try:
                        _repair_from_transcript(store, session_id, row, entry, item.agent, item.id,
                                                lambda item=item: _read_whole(item), pictures, names)
                    except Wanted:
                        if not _running(item):
                            results.append(_wanted(item, session_id, placed))
                            continue
            if alive and _unlinked(row, item):
                try:
                    _link_existing(store, session_id, item, row, entry)  # synced before its engine existed
                except Wanted:
                    if not _running(item):
                        results.append(_wanted(item, session_id, placed))
                        continue
                except Exception:  # noqa: BLE001 - tried again next time
                    _log.warning("%s conversation %s not put on its engine", item.agent, item.id, exc_info=True)
            more = reading is not None and reading.more
            # Of a part, the last turn is complete, whatever the conversation is doing.
            open_now = bool(live and not more and ((item.agent, item.id) in live or item.id in live))
            stamp = _file_stamp(item, open_now) if reading is None else reading.stamp
            if ((not refresh or (item.agent, item.id) not in refresh)
                    and _at_rest(item, entry, alive, stamp, open_now)):
                if stamp is not None and entry.get("file_stamp") is None and entry:
                    ledger.put(item.agent, item.id, {**entry, "file_stamp": stamp})
                if placed:
                    results.append({"agent": item.agent, "source_id": item.id, "session_id": session_id,
                                    "status": "unchanged", "turns_added": 0, "placed": True})
                continue
            if alive and _running(item):
                continue  # its turn is still being written by an engine here: read it once that ends
            if settle and time.time() - item.updated_at < settle:
                # Still being written: read once it rests, not on every poll while it streams.
                results.append({"agent": item.agent, "source_id": item.id, "status": "deferred"})
                continue
            from .engine_turns import started
            provider = _provider(item)
            if reading is not None:
                since = reading.since
            else:
                since = started((provider, item.id)) if provider else 0
            try:
                session = _read_clean(item, entry, alive) if reading is None else reading.session(state)
                if not alive and any(turn.stub for turn in session.turns):
                    raise Wanted()  # made anew, it needs every turn
                # A last message with no answer and no id yet is read once it has one; one
                # left like that is a message stopped before any answer, written as such.
                waiting = False
                if not open_now and not more and time.time() - item.updated_at < UNANSWERED_SECONDS:
                    written = int(entry.get("turns") or 0) if alive else 0
                    while (len(session.turns) > written and not session.turns[-1].blocks
                           and not session.turns[-1].turn_id):
                        session.turns.pop()
                        waiting = True
                if not any(t.blocks for t in session.turns):
                    if alive:
                        # Keep the mapping while the source is being rewritten.
                        results.append({"agent": item.agent, "source_id": item.id, "status": "deferred"})
                        continue
                    ledger.put(item.agent, item.id, {
                        **engine, "empty": True, "path": str(session.path),
                        "last_message_at": item.updated_at - 1 if waiting else item.updated_at,
                        **({"file_stamp": stamp} if stamp is not None else {}),
                    })
                    if waiting:
                        results.append({"agent": item.agent, "source_id": item.id, "status": "deferred"})
                    continue
                did_refresh: list[bool] = []
                if alive:
                    try:
                        # ``_append`` moves the entry's numbering on: a second try starts from the first's.
                        attempt = dict(entry)
                        try:
                            added = _append(store, session_id, item, session, attempt, since, open_now, did_refresh)
                        except _Whole:
                            session = _read_whole(item)
                            attempt = dict(entry)
                            did_refresh.clear()
                            added = _append(store, session_id, item, session, attempt, since, open_now, did_refresh)
                        entry = attempt
                    except _Busy:
                        # An engine turn started there since it was read: read it again after.
                        results.append({"agent": item.agent, "source_id": item.id, "status": "deferred"})
                        continue
                    if added < 0:
                        # Pure truncation in the app: the ledger stays at what was written, so
                        # turns added later branch past the common ancestor and clear stale open.
                        cleaned = {k: v for k, v in entry.items() if k != "open"}
                        ledger.put(item.agent, item.id, {
                            **cleaned, "last_message_at": item.updated_at,
                            **({"file_stamp": stamp} if stamp is not None else {}),
                        })
                        continue
                    status = "appended" if added else "unchanged"
                else:
                    new_id = session_id_for(item.agent, item.id, after=entry.get("session_id"))
                    if _deleted_here(store, new_id):
                        ledger.put(item.agent, item.id, {**entry, "session_id": new_id, "deleted": True})
                        continue
                    session_id = _create(store, item, session, agent_id or _default_agent_id(), open_now,
                                         session_id=new_id)
                    status, added = "created", len(session.turns)
                now = _session_meta(store, session_id) or {}
                # The thread's last turn here (not the head, when another branch is shown).
                if provider:
                    head = _tip(thread_records(now, item.id, provider=provider), now.get("head_id"))
                else:  # the reply of the conversation's last turn written here
                    head = reply_id(node_prefix(item.agent, item.id),
                                    len(session.turns) - 1 + int(entry.get("offset") or 0))
                ledger.put(item.agent, item.id, {
                    **engine, "session_id": session_id, "path": str(session.path),
                    "turns": len(session.turns), "last_node_id": head,
                    "last_fingerprint": session.turns[-1].fingerprint(),
                    "last_digest": session.turns[-1].digest(),
                    # One waiting for its answer is read again until it has one or stops waiting,
                    # one here in part until the rest is.
                    "last_message_at": item.updated_at - 1 if waiting or more else item.updated_at,
                    "imported_at": time.time(),
                    "offset": int(entry.get("offset") or 0) if alive else 0,
                    **({"file_stamp": stamp} if stamp is not None and not more else {}),
                    **({"open": True} if open_now else {}),
                })
                results.append({"agent": item.agent, "source_id": item.id, "session_id": session_id,
                                "status": status, "turns_added": added, "waiting": waiting,
                                "title": remove_secret_values(session.title),
                                **({"refreshed": True} if did_refresh and not added else {}),
                                **({"placed": True} if placed else {})})
            except Wanted:
                results.append(_wanted(item, session_id, placed))
            except Exception as exc:  # noqa: BLE001 - one unreadable conversation must not stop the rest
                _log.warning("%s conversation %s not synced", item.agent, item.id, exc_info=True)
                results.append({"agent": item.agent, "source_id": item.id, "status": "failed", "error": str(exc)})
    return results


def _wanted(item: Item, session_id: Optional[str], placed: bool) -> dict[str, Any]:
    return {"agent": item.agent, "source_id": item.id, "status": "wanted",
            **({"session_id": session_id, "placed": True} if placed else {})}


#: How long a last message with no answer and no id waits for one before it is written as stopped.
UNANSWERED_SECONDS = 60.0
