"""Read Hermes Agent's conversations (Nous Research): its own and its named profiles'.

Hermes keeps every conversation of a profile in one SQLite file,
``state.db`` in its folder (:func:`home`), and a named profile's in
``profiles/<name>/state.db`` beside it. ``sessions`` holds a row a
conversation, ``messages`` its messages in the order they were written, as
the OpenAI chat format has them:

    sessions  id "20261126_101500_ab12cd", source "cli", model "gpt-5.5",
              title "Go tests", cwd "/work/app", started_at 1795…, ended_at NULL,
              parent_session_id NULL, end_reason NULL
    messages  role "user", content "How do I run the tests?", timestamp 1795…
              role "assistant", content "", reasoning "Check the Makefile.",
                tool_calls '[{"id": "call_1", "function": {"name": "read_file",
                             "arguments": "{\\"path\\": \\"Makefile\\"}"}}]'
              role "tool", tool_call_id "call_1", tool_name "read_file", content "test: …"
              role "assistant", content "Run them with -race."

A content is the text as typed or ``"\\x00json:"`` and its parts (``text``,
``image_url`` with a ``data:`` URL). Newer stores mark rows: ``display_kind``
``hidden`` is never shown, ``display_metadata.model_only`` is scaffolding for
the model; a rewind sets ``active`` 0 on the rows it dropped and a compaction
keeps the turns it summed up with ``compacted`` 1, possibly beside copies of
them, read once. The compaction's handoff (``[CONTEXT COMPACTION — …]`` and
its summary) is context, the message after its end marker what was said.
``[SYSTEM: …]`` user rows are Hermes's own notices (a watched process
matched), not the person. An older Hermes compacted by ending the session
(``end_reason`` ``compression``) and going on in a child of it: that child is
the same conversation; any other session with a parent is a subagent's, not
listed. As magpie reads them (``internal/sessions/hermes.go``,
``transcript_hermes.go``, ``hermes_display.go``).

A turn's ``turn_id`` is the row id of the person's message that opens it (the
first copy's, so a compaction does not change it): the engine here
(``runtime.harnesses.hermes``) keeps the ids of the turns it ran
(``turn_ids``), and the app sync does not write those twice.

A turn runs while its last row is the person's message, a tool's result, or
an assistant's tool calls not all answered (``activity``); an answer with no
tool call ends it, as does the session's ``ended_at``.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import quote

from ._media_guard import document_label, media_label
from .model import HERMES, Activity, ExternalSession, ToolBlock, Turn

_log = logging.getLogger(__name__)

AGENT = HERMES

#: An open turn counts as running this long after the session's last row.
QUIET_SECONDS = 600.0

JSON_PREFIX = "\x00json:"
HANDOFF_END = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
MERGED_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
PRIOR_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
SUMMARY_STARTS = ("[CONTEXT COMPACTION — REFERENCE ONLY]", "[CONTEXT SUMMARY]:")
NOTICE_START = "[SYSTEM:"
_EMPTY = "''"  # SQL's empty text, a missing column's value


def default_home() -> Path:
    """Hermes's default folder, whatever HERMES_HOME says: ``%LOCALAPPDATA%\\hermes``
    on Windows, ``~/.hermes`` elsewhere."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "hermes"
    return Path.home() / ".hermes"


def home() -> Path:
    """Hermes's folder: ``$HERMES_HOME``, else :func:`default_home`."""
    named = os.environ.get("HERMES_HOME")
    return Path(named).expanduser() if named else default_home()


def default_homes() -> list[Path]:
    """Hermes's folder and each named profile's under it, those with a ``state.db``."""
    root = home()
    if root.parent.name == "profiles":
        root = root.parent.parent  # a profile's own home: its root holds them all
    homes = [root]
    try:
        homes += sorted(p for p in (root / "profiles").iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        pass
    found, seen = [], set()
    for folder in homes:
        db = folder / "state.db"
        try:
            real = db.resolve()
        except OSError:
            continue
        if db.is_file() and real not in seen:
            seen.add(real)
            found.append(folder)
    return found


@dataclass
class Conversation:
    id: str
    path: Path
    cwd: Optional[str]
    title: str
    updated_at: float
    #: The sessions it runs through, oldest first: a compaction's continuations after the first.
    sessions: list[str] = field(default_factory=list)


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1.0)


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _pick(cols: set[str], name: str, fallback: str) -> str:
    return f"COALESCE({name}, {fallback})" if name in cols else fallback


def _chains(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Each conversation's sessions and what its listing shows, subagents' left out."""
    cols = _columns(con, "sessions")
    if "id" not in cols:
        return []
    mcols = _columns(con, "messages")
    last = ("(SELECT MAX(timestamp) FROM messages m WHERE m.session_id = sessions.id)"
            if {"session_id", "timestamp"} <= mcols else "0")
    rows = con.execute(
        f"SELECT id, {_pick(cols, 'parent_session_id', _EMPTY)}, {_pick(cols, 'end_reason', _EMPTY)}, "
        f"{_pick(cols, 'title', _EMPTY)}, {_pick(cols, 'cwd', _EMPTY)}, {_pick(cols, 'hidden', '0')}, "
        f"{_pick(cols, 'started_at', '0')}, {_pick(cols, 'ended_at', '0')}, "
        f"{_pick(cols, 'last_activity_at', '0')}, COALESCE({last}, 0) FROM sessions").fetchall()
    sessions = {}
    for sid, parent, reason, title, cwd, hidden, *times in rows:
        sessions[str(sid)] = {"parent": str(parent or ""), "reason": str(reason or ""), "title": str(title or ""),
                              "cwd": str(cwd or ""), "hidden": bool(hidden),
                              "at": max(float(t or 0) for t in times)}
    continued: dict[str, str] = {}
    for sid, row in sessions.items():
        parent = sessions.get(row["parent"])
        if parent is not None and parent["reason"] == "compression":
            continued[row["parent"]] = sid
    chains = []
    for sid, row in sessions.items():
        if row["hidden"] or (row["parent"] and row["parent"] in sessions):
            continue  # a subagent's, or a compaction's continuation, read with the session it goes on
        chain = [sid]
        while chain[-1] in continued and continued[chain[-1]] not in chain:
            chain.append(continued[chain[-1]])
        tip = sessions[chain[-1]]
        chains.append({"id": sid, "sessions": chain, "title": tip["title"] or row["title"],
                       "cwd": tip["cwd"] or row["cwd"] or None,
                       "at": max(sessions[s]["at"] for s in chain)})
    return chains


def conversations(homes: Optional[list[Path]] = None) -> list[Conversation]:
    """Every conversation the person had with Hermes (subagents' left out), newest first."""
    found: list[Conversation] = []
    for home in homes if homes is not None else default_homes():
        path = Path(home) / "state.db"
        if not path.is_file():
            continue
        try:
            con = _connect(path)
        except sqlite3.Error:
            continue
        try:
            chains = _chains(con)
        except sqlite3.Error:
            _log.debug("Hermes store %s not read", path, exc_info=True)
            continue
        finally:
            con.close()
        for chain in chains:
            found.append(Conversation(chain["id"], path, chain["cwd"], chain["title"], chain["at"],
                                      chain["sessions"]))
    return sorted(found, key=lambda c: c.updated_at, reverse=True)


@dataclass
class _Row:
    id: int
    role: str
    content: str
    tool_calls: str
    tool_call_id: str
    tool_name: str
    display_kind: str
    reasoning: str
    at: float
    #: The id of the row's first copy (a compaction copies rows it keeps).
    first: int = 0


def _rows(con: sqlite3.Connection, sid: str, since_id: int = 0) -> list[_Row]:
    """The session's rows as Hermes shows them: a rewind's dropped rows and model-only
    scaffolding out, a compaction's copies once (the live one, else the newest)."""
    cols = _columns(con, "messages")
    if not {"session_id", "role"} <= cols:
        return []
    col = lambda name: name if name in cols else "NULL"  # noqa: E731
    reasoning = ("COALESCE(NULLIF(reasoning, ''), reasoning_content)" if {"reasoning", "reasoning_content"} <= cols
                 else col("reasoning") if "reasoning" in cols else col("reasoning_content"))
    rowid = _pick(cols, "id", "rowid")
    query = (f"SELECT {rowid}, role, {col('content')}, {col('tool_calls')}, {col('tool_call_id')}, "
             f"{col('tool_name')}, {col('display_kind')}, {col('display_metadata')}, {reasoning}, "
             f"{_pick(cols, 'timestamp', '0')}, {_pick(cols, 'active', '1')} "
             f"FROM messages WHERE session_id = ? AND {rowid} > ?")
    if "active" in cols:
        query += " AND (COALESCE(active, 1) != 0" + (" OR COALESCE(compacted, 0) != 0)" if "compacted" in cols else ")")
    query += f" ORDER BY {rowid}"
    picked: dict[tuple, int] = {}
    kept: list[tuple[_Row, int]] = []
    for rid, role, content, calls, call_id, name, kind, meta, thought, at, active in con.execute(query, (sid, since_id)):
        if _model_only(meta):
            continue
        row = _Row(int(rid), str(role or ""), content if isinstance(content, str) else "", str(calls or ""),
                   str(call_id or ""), str(name or ""), str(kind or ""), str(thought or ""), float(at or 0),
                   int(rid))
        shown = _display(row.content, row.display_kind) if row.role == "user" else content
        key = (row.role, shown, calls, call_id, name, row.at)
        if key in picked:
            i = picked[key]
            first = min(kept[i][0].first, row.id)
            if active > kept[i][1] or (active == kept[i][1] and row.id > kept[i][0].id):
                kept[i] = (row, active)
            kept[i][0].first = first
        else:
            picked[key] = len(kept)
            kept.append((row, active))
    return [row for row, _ in kept]


def _model_only(meta: Any) -> bool:
    if not isinstance(meta, str) or not meta:
        return False
    try:
        parsed = json.loads(meta)
    except json.JSONDecodeError:
        return False  # a malformed legacy value stays shown
    return isinstance(parsed, dict) and bool(parsed.get("model_only"))


def _starts_summary(text: str) -> bool:
    return text.lstrip().startswith(SUMMARY_STARTS)


def _live(text: str) -> Optional[str]:
    """What the person said in a compaction's handoff, None when it is not one."""
    if MERGED_DELIMITER in text:
        prior, summary = text.split(MERGED_DELIMITER, 1)
        if not _starts_summary(summary):
            return None
        prior = prior.strip()
        if prior.startswith(PRIOR_HEADER):
            prior = prior[len(PRIOR_HEADER):].strip()
        return prior or None
    if not _starts_summary(text) or HANDOFF_END not in text:
        return None
    return text.split(HANDOFF_END, 1)[1].strip() or None


def _display(content: str, kind: str) -> str:
    """A user row as its copies compare: the live words of a handoff."""
    if kind and kind != "hidden":
        return content
    text, _ = _content(content)
    return _live(text) or content


def _content(raw: str) -> tuple[str, list[tuple[str, str, Optional[str]]]]:
    """A row's words and pictures: the text as typed, or Hermes's encoded parts."""
    if not raw.startswith(JSON_PREFIX):
        return raw, []
    try:
        parts = json.loads(raw[len(JSON_PREFIX):])
    except json.JSONDecodeError:
        return raw[len(JSON_PREFIX):], []
    if not isinstance(parts, list):
        return raw[len(JSON_PREFIX):], []
    words, pictures = [], []
    for part in parts:
        if isinstance(part, str):
            words.append(part)
        elif isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"):
            words.append(str(part.get("text") or ""))
        elif isinstance(part, dict) and part.get("type") in ("image_url", "image", "input_image"):
            pictures.append(_picture(part))
        elif isinstance(part, dict) and part.get("type") in ("document", "input_file"):
            words.append(document_label(part))
        elif isinstance(part, dict) and part.get("type") in ("audio", "input_audio"):
            words.append("[audio]")
        elif isinstance(part, dict) and part.get("type") in ("video", "input_video"):
            words.append("[video]")
    return "\n".join(words), pictures


def _picture(part: dict[str, Any]) -> tuple[str, str, Optional[str]]:
    url = part.get("image_url")
    url = url.get("url") if isinstance(url, dict) else url or part.get("url") or ""
    if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
        head, data = url[5:].split(";base64,", 1)
        try:
            base64.b64decode(data, validate=True)
            mime = head.strip().lower() or "image/png"
            label = media_label(mime)
            if label != "[image]":
                return "", "", label
            return data, head or "image/png", "[image]"
        except ValueError:
            pass
    hint = part.get("mime_type") or part.get("mimeType") or part.get("media_type") or ""
    return "", "", media_label(hint) if hint else "[image]"


def said(raw: str) -> tuple[str, list[tuple[str, str, Optional[str]]]]:
    """What the person typed in a user row and the pictures they sent; no words for a
    handoff that carries no message, or Hermes's own notice."""
    text, pictures = _content(raw)
    live = _live(text)
    if live is not None:
        text = live
    elif _starts_summary(text) or text.lstrip().startswith(NOTICE_START):
        return "", []
    return text.strip(), pictures


def _calls(raw: str) -> list[tuple[str, str, Any]]:
    try:
        calls = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        return []
    found = []
    for k, call in enumerate(calls if isinstance(calls, list) else []):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                pass
        found.append((str(call.get("id") or call.get("call_id") or f"call_{k}"), str(fn.get("name") or "tool"), args))
    return found


def turn_id(row_id: int) -> str:
    """A turn's id: the row of the person's message that opens it."""
    return f"message:{row_id}"


def last_row_id(path: Path) -> int:
    """The newest message row in the store, 0 when it has none (or no store yet)."""
    if not Path(path).is_file():
        return 0
    con = _connect(Path(path))
    try:
        cols = _columns(con, "messages")
        if not cols:
            return 0
        found = con.execute(f"SELECT MAX({_pick(cols, 'id', 'rowid')}) FROM messages").fetchone()
    finally:
        con.close()
    return int(found[0]) if found and found[0] else 0


def turn_ids(path: Path, session_id: str, after: int) -> list[str]:
    """The ids of the turns the person's messages after row ``after`` open in a session
    and the sessions an older Hermes compacted it into."""
    if not Path(path).is_file():
        return []
    con = _connect(Path(path))
    try:
        cols, mcols = _columns(con, "sessions"), _columns(con, "messages")
        if not {"session_id", "role"} <= mcols:
            return []
        chain = [session_id]
        if {"parent_session_id", "end_reason"} <= cols:
            while len(chain) < 100:
                child = con.execute("SELECT s.id FROM sessions s JOIN sessions p ON p.id = s.parent_session_id "
                                    "WHERE p.id = ? AND p.end_reason = 'compression'", (chain[-1],)).fetchone()
                if not child or child[0] in chain:
                    break
                chain.append(str(child[0]))
        rowid = _pick(mcols, "id", "rowid")
        marks = ", ".join("?" for _ in chain)
        rows = con.execute(f"SELECT {rowid} FROM messages WHERE role = 'user' AND {rowid} > ? "
                           f"AND session_id IN ({marks}) ORDER BY {rowid}", (after, *chain)).fetchall()
    finally:
        con.close()
    return [turn_id(int(row[0])) for row in rows]


def parse(conversation: Conversation) -> ExternalSession:
    session = ExternalSession(agent=AGENT, source_id=conversation.id, path=conversation.path,
                              cwd=conversation.cwd, title=conversation.title)
    con = _connect(conversation.path)
    try:
        cols = _columns(con, "sessions")
        model = provider = ""
        rows: list[_Row] = []
        for sid in conversation.sessions or [conversation.id]:
            meta = con.execute(f"SELECT {_pick(cols, 'model', _EMPTY)}, {_pick(cols, 'billing_provider', _EMPTY)} "
                               "FROM sessions WHERE id = ?", (sid,)).fetchone()
            if meta:
                model, provider = str(meta[0] or model), str(meta[1] or provider)
            rows += _rows(con, sid)
    finally:
        con.close()
    turn: Optional[Turn] = None
    tools: dict[str, ToolBlock] = {}
    pending: list[ToolBlock] = []
    for row in rows:
        if row.display_kind == "hidden":
            continue
        ts = row.at or None
        if row.role == "user":
            text, images = said(row.content)
            text = "\n\n".join(p for p in [text] + [place for _, _, place in images if place] if p)
            if not text:
                continue  # Hermes's notice or a bare handoff: the turn it lands in goes on
            turn = Turn(user_text=text, timestamp=ts, ended_at=ts, images=images, model=model,
                        turn_id=turn_id(row.first or row.id))
            session.turns.append(turn)
            pending = []
        elif turn is None:
            continue
        elif row.role == "assistant":
            if row.reasoning.strip():
                turn.blocks.append({"type": "thinking", "text": row.reasoning})
            text, images = _content(row.content)
            body = "\n".join(p for p in [text] + [place for _, _, place in images if place] if p)
            if body.strip() and not _starts_summary(text):
                turn.blocks.append({"type": "text", "text": body})
            for call_id, name, args in _calls(row.tool_calls):
                tool = ToolBlock(call_id=call_id, name=name, arguments=args, timestamp=ts)
                turn.blocks.append(tool)
                tools[call_id] = tool
                pending.append(tool)
            turn.ended_at = ts or turn.ended_at
        elif row.role == "tool":
            tool = tools.get(row.tool_call_id) if row.tool_call_id else None
            if tool is None and pending:
                tool = pending[0]
            if tool is not None:
                text, images = _content(row.content)
                tool.result = "\n".join(p for p in [text] + [place for _, _, place in images if place] if p)
                if tool in pending:
                    pending.remove(tool)
            turn.ended_at = ts or turn.ended_at
    session.model, session.model_provider = model, provider
    if not session.title and session.turns:
        session.title = session.turns[0].user_text.strip().splitlines()[0][:80]
    return session


def _stamp(path: Path) -> Optional[tuple]:
    """The store's state: its file's and its write-ahead log's size and time (a WAL
    write leaves the file itself untouched)."""
    parts = []
    for side in ("", "-wal"):
        try:
            st = os.stat(f"{path}{side}")
        except OSError:
            if not side:
                return None
            parts.append(None)
            continue
        parts.append((st.st_mtime_ns, st.st_size))
    return tuple(parts)


def _activity_of(path: Path, sid: str) -> tuple[Optional[Activity], float]:
    con = _connect(path)
    try:
        cols = _columns(con, "sessions")
        ended = con.execute(f"SELECT {_pick(cols, 'ended_at', '0')} FROM sessions WHERE id = ?", (sid,)).fetchone()
        mcols = _columns(con, "messages")
        rowid = _pick(mcols, "id", "rowid")
        # Only the last turn's rows say what it does: from the person's last message on.
        start = con.execute(f"SELECT MAX({rowid}) FROM messages WHERE session_id = ? AND role = 'user'",
                            (sid,)).fetchone()
        rows = _rows(con, sid, int(start[0]) - 1 if start and start[0] else 0)
    finally:
        con.close()
    written = max((r.at for r in rows), default=0.0)
    if ended and ended[0]:
        return None, written
    since: Optional[float] = None
    open_turn = False
    waiting: dict[str, str] = {}
    for row in rows:
        if row.role == "user":
            open_turn, waiting, since = True, {}, row.at or None
        elif row.role == "assistant" and open_turn:
            calls = _calls(row.tool_calls)
            waiting = {call_id: name for call_id, name, _ in calls}
            if not calls:
                open_turn = False
        elif row.role == "tool":
            if row.tool_call_id in waiting:
                waiting.pop(row.tool_call_id)
            elif waiting:
                waiting.pop(next(iter(waiting)))
    if not open_turn:
        return None, written
    if waiting:
        return Activity("tool", next(iter(waiting.values())), since), written
    return Activity("thinking", None, since), written


#: What each conversation's last session said of its turn when last read: (the store's
#: state, the activity, its last row's time).
_doing: dict[tuple[str, str], tuple[tuple, Optional[Activity], float]] = {}
_doing_lock = threading.Lock()


def activity(conversation: Union[Conversation, Path, str]) -> Optional[Activity]:
    """What the conversation is doing now in Hermes, None when no turn runs. A path is
    ``state.db#<session id>``, as magpie names one."""
    if isinstance(conversation, Conversation):
        path, sid = Path(conversation.path), (conversation.sessions or [conversation.id])[-1]
    else:
        text, _, sid = str(conversation).rpartition("#")
        path = Path(text)
        if not text or not sid:
            return None
    stamp = _stamp(path)
    if stamp is None:
        return None
    key = (str(path), sid)
    with _doing_lock:
        known = _doing.get(key)
        if known is None or known[0] != stamp:
            try:
                found, written = _activity_of(path, sid)
            except sqlite3.Error:
                _log.debug("Hermes store %s not read", path, exc_info=True)
                return known[1] if known else None
            known = (stamp, found, written)
            _doing[key] = known
    _stamp_, found, written = known
    if found is None or time.time() - written > QUIET_SECONDS:
        return None
    return found
