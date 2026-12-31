"""Read Cursor's agent conversations: the editor's chats and its ``cursor-agent`` command's.

The editor keeps every chat in one SQLite file of several GB,
``~/Library/Application Support/Cursor/User/globalStorage/state.vscdb``
(``~/.config/Cursor/User`` on Linux, ``%APPDATA%\\Cursor\\User`` on Windows),
as JSON values of its ``cursorDiskKV`` table: ``composerData:<chat id>`` the
chat, naming its messages in order, and ``bubbleId:<chat id>:<message id>``
each message (``type`` 1 the person's, 2 the agent's):

    composerData:c528…  {"composerId": "c528…", "name": "Port the parser",
                         "createdAt": 1788…, "lastUpdatedAt": 1788…, "status": "completed",
                         "fullConversationHeadersOnly": [{"bubbleId": "2754…", "type": 1}, …],
                         "workspaceIdentifier": {"uri": {"fsPath": "/work/app"}},
                         "subagentInfo": {"parentComposerId": "…"}}   (a subagent's chat)
    bubbleId:c528…:2754…  {"type": 1, "text": "port the parser", "createdAt": "…Z",
                           "images": [{"uuid": "…"}], "modelInfo": {"modelName": "…"}}
    bubbleId:c528…:01ce…  {"type": 2, "thinking": {"text": "…"}}
    bubbleId:c528…:f2bd…  {"type": 2, "toolFormerData": {"toolCallId": "…", "name": "read_file_v2",
                           "status": "completed", "rawArgs": "{\\"path\\": …}", "result": "…"}}
    bubbleId:c528…:9a01…  {"type": 2, "text": "Ported."}

A ``type`` 1 message with ``isSimulatedMsg`` is Cursor's (a subagent's task
done, a summary), not the person's; a chat with ``subagentInfo`` or
``isBestOfNSubcomposer`` is part of the chat that started it, not listed. A
chat that names no folder is found in a workspace's own store,
``workspaceStorage/<hash>/state.vscdb`` (``composer.composerData``) beside its
``workspace.json``. Older chats hold their messages inline, in ``conversation``.

``cursor-agent`` keeps a chat in ``~/.cursor/chats/<md5 of its folder>/<id>/``
(``$CURSOR_CONFIG_DIR``): ``store.db``'s ``meta`` row ``0`` is its metadata
as hex JSON (``name``, ``createdAt``, ``lastUsedModel``, ``latestRootBlobId``,
``subagentInfo`` for a subagent's), its ``blobs`` content-addressed by
SHA-256; the root blob is protobuf naming the messages in order (field 1,
those a compaction summed up in the archives of field 13), each message the
AI SDK's JSON (``role``, ``content`` of text, reasoning, tool-call,
tool-result parts). What the person typed is in ``<user_query>``, beside the
context Cursor adds (``<user_info>``, ``<rules>``, …). ``meta.json`` beside
it has the title, the times and the folder. As magpie reads them
(``internal/sessions/cursor.go``, ``cursor_editor.go``; it reads the editor's
store in place, never a copy of it: ``cursor_snapshot.go``). A turn's id is
the blob id of the person's message (``user_turns``), which the Cursor engine
reads back after its turn so the app sync does not write that turn twice.

An editor chat's turn runs while it is ``generating``; a tool whose status is
``loading`` then is the one running. A ``cursor-agent`` chat's runs while its
last message is the person's, a tool's result, or tool calls not all
answered (``activity``).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional, Union
from urllib.parse import quote

from openprogram.host._platform.filesystem import file_uri_path

from .model import CURSOR, Activity, ExternalSession, ToolBlock, Turn
from .timeparse import parse_timestamp

_log = logging.getLogger(__name__)

AGENT = CURSOR

#: An open turn counts as running this long after the chat's last write.
QUIET_SECONDS = 600.0
EDITOR_DB = Path("globalStorage") / "state.vscdb"
STORE = "store.db"
#: The name a chat has until Cursor gives it one.
UNNAMED = "New Agent"
#: Messages of an editor chat's last turn read for what it does, from the newest back.
TAIL_MESSAGES = 40

_QUERY = re.compile(r"<user_query>(.*?)</user_query>", re.S)
_TAGS = ("user_info|project_layout|rules|always_applied_workspace_rules|agent_requestable_workspace_rules|"
         "user_rules|agent_skills|available_skills|open_and_recently_viewed_files|system_reminder|system-reminder|"
         "instructions_update|mcp_instructions|mcp_file_system|mcp_file_system_servers|git_status|"
         "agent_transcripts|cursor_rules_context|attached_files|system_notification|task_notification|"
         "agent_notification")
_CONTEXT = re.compile(rf"<({_TAGS})(?:\s[^>]*)?>.*?</({_TAGS})>", re.S)


def _editor_home() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Cursor" / "User"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Cursor" / "User"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Cursor" / "User"


def default_homes() -> list[Path]:
    """The editor's ``User`` folder and ``cursor-agent``'s config folder."""
    if os.environ.get("CURSOR_CONFIG_DIR"):
        cli = Path(os.environ["CURSOR_CONFIG_DIR"])
    elif os.environ.get("XDG_CONFIG_HOME"):
        cli = Path(os.environ["XDG_CONFIG_HOME"]) / "cursor"
    else:
        cli = Path.home() / ".cursor"
    return [_editor_home(), cli]


@dataclass
class Conversation:
    id: str
    path: Path
    cwd: Optional[str]
    title: str
    updated_at: float

    @property
    def in_editor(self) -> bool:
        """An editor chat (``path`` is the editor's store), not a ``cursor-agent`` one."""
        return self.path.name != STORE


def _connect(path: Path, *, untouched: bool = False) -> sqlite3.Connection:
    """Read-only, in place. ``untouched`` opens a store with no log to replay immutable,
    which writes no ``-shm`` beside it."""
    mode = "mode=ro"
    if untouched:
        try:
            log = os.stat(f"{path}-wal").st_size
        except OSError:
            log = 0
        if not log:
            mode += "&immutable=1"
    return sqlite3.connect(f"file:{quote(str(path))}?{mode}", uri=True, timeout=1.0)


def _json(raw: Any) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return None


def _ms(value: Any) -> float:
    try:
        return float(value or 0) / 1000
    except (TypeError, ValueError):
        return 0.0


def _title(name: Any) -> str:
    name = " ".join(str(name or "").split())
    return "" if name == UNNAMED else name


def typed(text: str) -> str:
    """What the person typed: their ``<user_query>``, else the words out of the context
    Cursor put beside them; context alone is nothing."""
    queries = _QUERY.findall(text or "")
    if queries:
        return "\n".join(queries).strip()
    rest = _CONTEXT.sub("", text or "").strip()
    return "" if rest.startswith("<") else rest


# -- the editor ---------------------------------------------------------------------


def _is_own(chat: dict[str, Any]) -> bool:
    """A chat the person had, not a subagent's, one of a best-of-N's runs, or archived."""
    if chat.get("subagentInfo") or chat.get("isBestOfNSubcomposer") or chat.get("isArchived"):
        return False
    return any(isinstance(h, dict) and h.get("type") == 1
               for h in (chat.get("fullConversationHeadersOnly") or chat.get("conversation") or []))


def _editor_updated(chat: dict[str, Any]) -> float:
    headers = chat.get("fullConversationHeadersOnly") or []
    last = parse_timestamp(headers[-1].get("createdAt")) if headers and isinstance(headers[-1], dict) else None
    return max(_ms(chat.get("createdAt")), _ms(chat.get("lastUpdatedAt")),
               _ms(chat.get("conversationCheckpointLastUpdatedAt")), last or 0.0)


def _folder(uri: Any) -> Optional[str]:
    return file_uri_path(str(uri or "")) or None


def _workspace_folders(home: Path) -> dict[str, str]:
    """Each chat's folder, by its id, as each workspace's store lists its chats."""
    found: dict[str, str] = {}
    try:
        spaces = list((home / "workspaceStorage").iterdir())
    except OSError:
        return found
    for space in spaces:
        try:
            folder = _folder((json.loads((space / "workspace.json").read_text(encoding="utf-8")) or {}).get("folder"))
        except (OSError, json.JSONDecodeError, AttributeError):
            continue
        db = space / "state.vscdb"
        if not folder or not db.is_file():
            continue
        try:
            con = _connect(db)
            try:
                row = con.execute("SELECT value FROM ItemTable WHERE key = 'composer.composerData'").fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        listed = _json(row[0]) if row else None
        for chat in listed.get("allComposers") or [] if isinstance(listed, dict) else []:
            if isinstance(chat, dict) and chat.get("composerId"):
                found.setdefault(str(chat["composerId"]), folder)
    return found


#: Each editor chat as last listed, by store and chat key: (its size and ``lastUpdatedAt``
#: then, the chat or None when it is not the person's own).
_listed: dict[tuple[str, str], tuple[tuple, Optional[Conversation]]] = {}


def _sql_json_truthy(path: str) -> str:
    """SQLite predicate matching Python ``bool(chat.get(...))`` for one JSON field."""
    return (
        f"(CASE json_type(value, '{path}') "
        f"WHEN 'true' THEN 1 "
        f"WHEN 'object' THEN json_extract(value, '{path}') != '{{}}' "
        f"WHEN 'array' THEN json_array_length(value, '{path}') > 0 "
        f"WHEN 'text' THEN length(json_extract(value, '{path}')) > 0 "
        f"WHEN 'integer' THEN json_extract(value, '{path}') != 0 "
        f"WHEN 'real' THEN json_extract(value, '{path}') != 0 "
        f"ELSE 0 END)"
    )


_OWN_COMPOSER_WHERE = (
    "key >= 'composerData:' AND key < 'composerData;' "
    "AND json_valid(value) "
    "AND json_type(value) = 'object' "
    f"AND NOT {_sql_json_truthy('$.subagentInfo')} "
    f"AND NOT {_sql_json_truthy('$.isBestOfNSubcomposer')} "
    f"AND NOT {_sql_json_truthy('$.isArchived')} "
    f"AND ({_sql_json_truthy('$.fullConversationHeadersOnly')} OR {_sql_json_truthy('$.conversation')}) "
    f"AND {_sql_json_truthy('$.composerId')}"
)


def _editor_conversation(db: Path, raw: Any) -> Optional[Conversation]:
    chat = _json(raw)
    if not isinstance(chat, dict) or not chat.get("composerId") or not _is_own(chat):
        return None
    cid = str(chat["composerId"])
    title = _title(chat.get("name"))
    if not title:
        first = next((h for h in chat.get("fullConversationHeadersOnly") or []
                      if isinstance(h, dict) and h.get("type") == 1), {})
        preview = str((first.get("grouping") or {}).get("textPreview") or "").strip()
        title = preview.splitlines()[0][:80] if preview else ""
    return Conversation(cid, db, _chat_folder(chat), title, _editor_updated(chat))


def _editor_conversations(home: Path) -> list[Conversation]:
    """The editor's chats. Cursor writes its store all the time it runs, so a listing filters
    out provably non-own chats in SQL, reads candidate chats' size and ``lastUpdatedAt`` only,
    and streams the whole chat of those that moved one row at a time."""
    db = home / EDITOR_DB
    if not db.is_file():
        return []
    store = str(db)
    updates: list[tuple[str, tuple, Optional[Conversation]]] = []
    pending_folders: list[Conversation] = []
    try:
        con = _connect(db)
        try:
            # A range on the key's index: LIKE would read every message of every chat.
            marks = con.execute(
                "SELECT key, length(value), json_extract(value, '$.lastUpdatedAt'), "
                f"json_extract(value, '$.isArchived') FROM cursorDiskKV WHERE {_OWN_COMPOSER_WHERE}"
            ).fetchall()
            mark_by_key = {key: (size, updated, archived) for key, size, updated, archived in marks}
            moved = [key for key, mark in mark_by_key.items()
                     if (_listed.get((store, key)) or ((),))[0] != mark]
            for at in range(0, len(moved), 500):
                part = moved[at:at + 500]
                rows = con.execute(
                    f"SELECT key, value FROM cursorDiskKV WHERE key IN ({','.join('?' * len(part))})",
                    part,
                )
                for key, raw in rows:
                    found = _editor_conversation(db, raw)
                    del raw
                    if found is not None and found.cwd is None:
                        pending_folders.append(found)
                    updates.append((key, mark_by_key[key], found))
        finally:
            con.close()
    except sqlite3.Error:
        # As last listed: a store that cannot be read now is not one whose chats were deleted.
        _log.debug("Cursor's store %s not read", db, exc_info=True)
        updates, mark_by_key = [], {key: () for listed_store, key in _listed if listed_store == store}
    if pending_folders:
        folders = _workspace_folders(home)
        for conv in pending_folders:
            conv.cwd = folders.get(conv.id)
    for key, mark, found in updates:
        _listed[(store, key)] = (mark, found)
    present = set(mark_by_key)
    for gone in [k for k in _listed if k[0] == store and k[1] not in present]:
        _listed.pop(gone)
    return [c for (listed_store, _), (_, c) in _listed.items() if listed_store == store and c is not None]


def _chat_folder(chat: dict[str, Any]) -> Optional[str]:
    space = chat.get("workspaceIdentifier")
    uri = space.get("uri") if isinstance(space, dict) else None
    if not isinstance(uri, dict):
        return None
    path = uri.get("fsPath")
    if path or uri.get("scheme", "file") != "file":
        return path or uri.get("path") or None
    # VS Code writes ``fsPath`` only once it was asked for; ``path`` is the URI's
    # own, ``/c:/Users/me/proj`` on Windows.
    return _folder(f"file://{uri.get('authority') or ''}{quote(str(uri.get('path') or ''), errors='surrogatepass')}")


def _composer(con: sqlite3.Connection, cid: str) -> dict[str, Any]:
    row = con.execute("SELECT value FROM cursorDiskKV WHERE key = ?", (f"composerData:{cid}",)).fetchone()
    chat = _json(row[0]) if row else None
    return chat if isinstance(chat, dict) else {}


def _bubbles(con: sqlite3.Connection, cid: str, chat: dict[str, Any],
             headers: Optional[list] = None) -> Iterator[dict[str, Any]]:
    """The chat's messages in order, each with the time its header gives it."""
    if headers is None and not chat.get("fullConversationHeadersOnly"):
        for bubble in chat.get("conversation") or []:
            if isinstance(bubble, dict):
                yield bubble
        return
    for header in headers if headers is not None else chat.get("fullConversationHeadersOnly") or []:
        if not isinstance(header, dict) or not header.get("bubbleId"):
            continue
        row = con.execute("SELECT value FROM cursorDiskKV WHERE key = ?",
                          (f"bubbleId:{cid}:{header['bubbleId']}",)).fetchone()
        bubble = _json(row[0]) if row else None
        if isinstance(bubble, dict):
            bubble.setdefault("createdAt", header.get("createdAt"))
            yield bubble


def _arguments(tool: dict[str, Any]) -> Any:
    for key in ("rawArgs", "params"):
        raw = tool.get(key)
        if isinstance(raw, str) and raw:
            parsed = _json(raw)
            return parsed if parsed is not None else raw
        if raw:
            return raw
    return None


def _editor_tool(tool: dict[str, Any], ts: Optional[float], running: bool) -> ToolBlock:
    """A tool call and its result; one still ``loading`` in a chat no longer at work was
    left so when its turn stopped, and has none to come."""
    status = str(tool.get("status") or "")
    result = tool.get("result")
    if result is not None and not isinstance(result, str):
        result = json.dumps(result, ensure_ascii=False)
    if result is None and (status != "loading" or not running):
        result = status if status in ("error", "cancelled") else ""
    return ToolBlock(call_id=str(tool.get("toolCallId") or tool.get("modelCallId") or ""),
                     name=str(tool.get("name") or "tool"), arguments=_arguments(tool), result=result,
                     is_error=status == "error", timestamp=ts)


def _parse_editor(conversation: Conversation, session: ExternalSession) -> None:
    con = _connect(conversation.path)
    try:
        chat = _composer(con, conversation.id)
        bubbles = list(_bubbles(con, conversation.id, chat))
        texts = _edit_texts(con, bubbles)
    finally:
        con.close()
    fallback = _ms(chat.get("createdAt")) or None
    model = str((chat.get("modelConfig") or {}).get("modelName") or "")
    turn: Optional[Turn] = None
    for k, bubble in enumerate(bubbles):
        ts = parse_timestamp(bubble.get("createdAt")) or (fallback if turn is None else turn.ended_at)
        if bubble.get("type") == 1:
            if bubble.get("isSimulatedMsg"):
                continue  # Cursor's own message: a subagent's task done, a summary
            text = typed(str(bubble.get("text") or ""))
            images = [("", "", "[image]") for _ in bubble.get("images") or []]
            text = "\n\n".join(p for p in [text] + [place for _, _, place in images] if p)
            if not text:
                continue
            model = str((bubble.get("modelInfo") or {}).get("modelName") or model)
            turn = Turn(user_text=text, timestamp=ts, ended_at=ts, images=images, model=model,
                        turn_id=str(bubble.get("bubbleId") or "") or None)
            session.turns.append(turn)
        elif turn is None or bubble.get("type") != 2:
            continue
        else:
            thinking = bubble.get("thinking")
            if isinstance(thinking, dict) and str(thinking.get("text") or "").strip():
                turn.blocks.append({"type": "thinking", "text": str(thinking["text"])})
            if isinstance(bubble.get("toolFormerData"), dict):
                tool = _editor_tool(bubble["toolFormerData"], ts, _generating(chat))
                _with_change(tool, texts)
                tool.call_id = tool.call_id or f"{conversation.id}:{k}"
                turn.blocks.append(tool)
            if str(bubble.get("text") or "").strip():
                turn.blocks.append({"type": "text", "text": str(bubble["text"])})
            for _ in bubble.get("images") or []:
                turn.blocks.append({"type": "text", "text": "[image]"})
            turn.ended_at = ts or turn.ended_at
    session.model = next((t.model for t in reversed(session.turns) if t.model), model)


#: A file's text before or after an edit is shown up to this size.
EDIT_TEXT_BYTES = 256 << 10


def _content_ids(result: Any) -> tuple[str, str]:
    found = _json(result) if isinstance(result, str) else result
    if not isinstance(found, dict):
        return "", ""
    return str(found.get("beforeContentId") or ""), str(found.get("afterContentId") or "")


def _edit_texts(con: sqlite3.Connection, bubbles: list[dict[str, Any]]) -> dict[str, str]:
    """The texts Cursor kept of the files its edits changed, by content id: an
    ``edit_file_v2`` call names the file's text before and after it, not the change."""
    wanted: set[str] = set()
    for bubble in bubbles:
        tool = bubble.get("toolFormerData")
        if isinstance(tool, dict) and tool.get("name") == "edit_file_v2":
            wanted.update(i for i in _content_ids(tool.get("result")) if i)
    found: dict[str, str] = {}
    listed = sorted(wanted)
    for at in range(0, len(listed), 500):
        part = listed[at:at + 500]
        for key, value in con.execute(f"SELECT key, value FROM cursorDiskKV WHERE key IN ({','.join('?' * len(part))}) "
                                      f"AND length(value) <= {EDIT_TEXT_BYTES}", part):
            text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
            if isinstance(text, str):
                found[key] = text
    return found


def _with_change(tool: ToolBlock, texts: dict[str, str]) -> None:
    """An ``edit_file_v2`` call with the file's text before and after it, as an edit's
    ``old_string`` and ``new_string``; a file it made is all new."""
    if tool.name != "edit_file_v2" or not isinstance(tool.arguments, dict):
        return
    before, after = _content_ids(tool.result)
    if after not in texts or (before and before not in texts):
        return
    tool.arguments = {**tool.arguments, "old_string": texts.get(before, ""), "new_string": texts[after]}
    tool.result = "The file was edited."


def _generating(chat: dict[str, Any]) -> bool:
    return chat.get("status") == "generating" or bool(chat.get("generatingBubbleIds"))


def _editor_activity(path: Path, cid: str) -> tuple[Optional[Activity], float]:
    con = _connect(path)
    try:
        chat = _composer(con, cid)
        headers = [h for h in chat.get("fullConversationHeadersOnly") or [] if isinstance(h, dict)]
        tail = headers[-TAIL_MESSAGES:]
        tools = [b.get("toolFormerData") for b in _bubbles(con, cid, chat, tail)
                 if b.get("type") == 2 and isinstance(b.get("toolFormerData"), dict)] if tail else []
    finally:
        con.close()
    written = _editor_updated(chat)
    if not _generating(chat):
        return None, written
    # The turn began with the person's last message; Cursor's own count as the agent's work.
    opened = next((h for h in reversed(headers) if h.get("type") == 1), {})
    since = parse_timestamp(opened.get("createdAt"))
    loading = [t for t in tools if t.get("status") == "loading"]
    if loading:
        return Activity("tool", str(loading[-1].get("name") or "tool"), since), written
    return Activity("thinking", None, since), written


# -- cursor-agent -------------------------------------------------------------------


def _fields(data: bytes, wanted: int, varint: int = -1) -> tuple[list[bytes], int]:
    """A protobuf message's bytes fields of one number and its varint of another, unschemed."""
    found: list[bytes] = []
    number_value = 0
    i, n = 0, len(data)

    def uvarint() -> int:
        nonlocal i
        shift = value = 0
        while i < n:
            byte = data[i]
            i += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
            shift += 7
        raise ValueError("cut short")

    try:
        while i < n:
            key = uvarint()
            number, kind = key >> 3, key & 7
            if kind == 0:
                value = uvarint()
                if number == varint:
                    number_value = value
            elif kind == 1:
                i += 8
            elif kind == 2:
                length = uvarint()
                if i + length > n:
                    break
                if number == wanted:
                    found.append(data[i:i + length])
                i += length
            elif kind == 5:
                i += 4
            else:
                break
    except ValueError:
        pass
    return found, number_value


def _store_meta(con: sqlite3.Connection) -> dict[str, Any]:
    row = con.execute("SELECT value FROM meta WHERE key = '0'").fetchone()
    raw = str(row[0] if row and row[0] is not None else "").strip()
    if raw and not raw.startswith("{"):
        try:
            raw = bytes.fromhex(raw).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return {}
    meta = _json(raw)
    return meta if isinstance(meta, dict) else {}


def _blob(con: sqlite3.Connection, blob_id: bytes) -> Optional[bytes]:
    row = con.execute("SELECT data FROM blobs WHERE id = ?", (blob_id.hex(),)).fetchone()
    if not row or row[0] is None:
        return None
    return row[0] if isinstance(row[0], bytes) else str(row[0]).encode("utf-8")


def _store_entries(con: sqlite3.Connection, root: str) -> list[tuple[str, dict[str, Any]]]:
    """A chat's messages in order, each with its id: those a compaction summed up first,
    then its own. The id is the message's blob id, with ``:<n>`` for its ``n``-th repeat
    (blobs are content-addressed, so a message said twice is one blob)."""
    try:
        state = _blob(con, bytes.fromhex(root)) if root else None
    except ValueError:
        return []
    if state is None:
        return []
    ids: list[bytes] = []
    for archive in _fields(state, 13)[0]:
        data = _blob(con, archive)
        if data is not None:
            ids += _fields(data, 1)[0]
    ids += _fields(state, 1)[0]
    found = []
    seen: dict[str, int] = {}
    for blob_id in ids:
        key = blob_id.hex()
        repeat = seen.get(key, 0)
        seen[key] = repeat + 1
        message = _json(_blob(con, blob_id))
        if isinstance(message, dict):
            found.append((f"{key}:{repeat}" if repeat else key, message))
    return found


def _store_messages(con: sqlite3.Connection, root: str) -> list[dict[str, Any]]:
    """A chat's messages in order: those a compaction summed up first, then its own."""
    return [message for _, message in _store_entries(con, root)]


def _meta_file(folder: Path) -> dict[str, Any]:
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _written(store: Path) -> float:
    times = []
    for side in (store, Path(f"{store}-wal"), store.parent / "meta.json"):
        try:
            times.append(side.stat().st_mtime)
        except OSError:
            pass
    return max(times, default=0.0)


#: Each ``cursor-agent`` chat as it was last read, by its store.
_cli_listed: dict[Path, Conversation] = {}


def _cli_conversations(home: Path) -> list[Conversation]:
    found = []
    for store in home.glob(f"chats/*/*/{STORE}"):
        folder = store.parent
        side = _meta_file(folder)
        if side.get("isSubagent"):
            continue
        try:
            con = _connect(store, untouched=True)
            try:
                meta = _store_meta(con)
            finally:
                con.close()
        except sqlite3.Error:
            meta = {}
        if not meta:
            if (known := _cli_listed.get(store)) is not None:
                found.append(known)     # being written: not one that was deleted
            continue
        if meta.get("subagentInfo") or not meta.get("latestRootBlobId"):
            continue  # a subagent's chat, part of its parent's; or one nothing was said in
        updated = max(_ms(side.get("updatedAtMs")), _ms(meta.get("createdAt")), _written(store))
        found.append(Conversation(folder.name, store, side.get("cwd") or None,
                                  _title(side.get("title")) or _title(meta.get("name")), updated))
        _cli_listed[store] = found[-1]
    return found


def _parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [p for p in content if isinstance(p, dict)] if isinstance(content, list) else []


def _output(part: dict[str, Any]) -> str:
    value = part.get("result", part.get("output"))
    if isinstance(value, dict) and "value" in value:
        value = value["value"]  # the AI SDK's {type: "text" | "json", value}
    if isinstance(value, str):
        return value
    return "" if value is None else json.dumps(value, ensure_ascii=False)


def _picture(part: dict[str, Any]) -> tuple[str, str, Optional[str]]:
    data = part.get("image", part.get("data"))
    mime = str(part.get("mimeType") or part.get("mediaType") or "image/png")
    if isinstance(data, str) and data.startswith("data:") and ";base64," in data:
        mime, data = data[5:].split(";base64,", 1)
    if isinstance(data, str):
        try:
            base64.b64decode(data, validate=True)
            return data, mime, "[image]"
        except ValueError:
            pass
    return "", "", "[image]"


def _is_picture(part: dict[str, Any]) -> bool:
    return part.get("type") == "image" or (
        part.get("type") == "file" and str(part.get("mediaType") or part.get("mimeType") or "").startswith("image/"))


def _parse_cli(conversation: Conversation, session: ExternalSession) -> None:
    con = _connect(conversation.path, untouched=True)
    try:
        meta = _store_meta(con)
        entries = _store_entries(con, str(meta.get("latestRootBlobId") or ""))
    finally:
        con.close()
    side = _meta_file(conversation.path.parent)
    session.cwd = session.cwd or side.get("cwd") or None
    session.model = str(meta.get("lastUsedModel") or "")
    started = _ms(side.get("createdAtMs")) or _ms(meta.get("createdAt")) or None
    tools: dict[str, ToolBlock] = {}
    turn: Optional[Turn] = None
    for k, (message_id, message) in enumerate(entries):
        role = message.get("role")
        parts = _parts(message.get("content"))
        if role == "user":
            text = _user_text(parts)
            images = [_picture(p) for p in parts if _is_picture(p)]
            text = "\n\n".join(p for p in [text] + [place for _, _, place in images] if p)
            if not text:
                continue  # context Cursor added, not the person
            # The turn's id is its message's, which the engine reads back once its turn ends.
            turn = Turn(user_text=text, timestamp=None if session.turns else started, images=images,
                        model=session.model, turn_id=message_id)
            session.turns.append(turn)
        elif turn is None:
            continue
        elif role == "assistant":
            for part in parts:
                kind = part.get("type")
                if kind == "reasoning" and str(part.get("text") or "").strip():
                    turn.blocks.append({"type": "thinking", "text": str(part["text"])})
                elif kind == "text" and str(part.get("text") or "").strip():
                    turn.blocks.append({"type": "text", "text": str(part["text"])})
                elif _is_picture(part):
                    turn.blocks.append({"type": "text", "text": "[image]"})
                elif kind == "tool-call":
                    tool = ToolBlock(call_id=str(part.get("toolCallId") or f"{k}:{len(tools)}"),
                                     name=str(part.get("toolName") or "tool"),
                                     arguments=part.get("input", part.get("args")))
                    tools[tool.call_id] = tool
                    turn.blocks.append(tool)
        elif role == "tool":
            for part in parts:
                if part.get("type") == "tool-result" and str(part.get("toolCallId")) in tools:
                    tool = tools[str(part["toolCallId"])]
                    tool.result = _output(part)
                    tool.is_error = bool(part.get("isError")) or (
                        isinstance(part.get("output"), dict) and str(part["output"].get("type", "")).startswith("error"))
    if session.turns:
        session.turns[-1].ended_at = _ms(side.get("updatedAtMs")) or conversation.updated_at or None


def _user_text(parts: list[dict[str, Any]]) -> str:
    return typed("\n".join(str(p.get("text") or "") for p in parts if p.get("type") == "text"))


def user_turns(store: Path) -> list[tuple[str, str]]:
    """A ``cursor-agent`` chat's turns in order: the id (``Turn.turn_id``) and the words of each
    message the person wrote. ``store`` is the chat's ``store.db``."""
    try:
        con = _connect(store, untouched=True)
        try:
            entries = _store_entries(con, str(_store_meta(con).get("latestRootBlobId") or ""))
        finally:
            con.close()
    except sqlite3.Error:
        return []
    found = []
    for message_id, message in entries:
        parts = _parts(message.get("content"))
        if message.get("role") == "user" and (_user_text(parts) or any(_is_picture(p) for p in parts)):
            found.append((message_id, _user_text(parts)))
    return found


def cli_store(chat_id: str, homes: Optional[list[Path]] = None) -> Optional[Path]:
    """The ``store.db`` of ``cursor-agent`` chat ``chat_id``, None while it has none."""
    if not re.fullmatch(r"[\w-]+", chat_id or ""):
        return None
    for home in homes if homes is not None else default_homes()[1:]:
        for store in Path(home).glob(f"chats/*/{chat_id}/{STORE}"):
            return store
    return None


def _cli_activity(path: Path) -> tuple[Optional[Activity], float]:
    con = _connect(path, untouched=True)
    try:
        messages = _store_messages(con, str(_store_meta(con).get("latestRootBlobId") or ""))
    finally:
        con.close()
    open_turn = False
    waiting: dict[str, str] = {}
    for message in messages:
        role, parts = message.get("role"), _parts(message.get("content"))
        if role == "user":
            if typed("\n".join(str(p.get("text") or "") for p in parts if p.get("type") == "text")) or any(
                    _is_picture(p) for p in parts):
                open_turn, waiting = True, {}
        elif role == "assistant" and open_turn:
            calls = {str(p.get("toolCallId")): str(p.get("toolName") or "tool")
                     for p in parts if p.get("type") == "tool-call"}
            waiting = calls
            if not calls:
                open_turn = False
        elif role == "tool":
            for part in parts:
                if part.get("type") == "tool-result":
                    waiting.pop(str(part.get("toolCallId")), None)
    written = _written(path)
    if not open_turn:
        return None, written
    if waiting:
        return Activity("tool", next(reversed(waiting.values())), None), written
    return Activity("thinking", None, None), written


# -- both ---------------------------------------------------------------------------


def conversations(homes: Optional[list[Path]] = None) -> list[Conversation]:
    """Every chat the person had in Cursor (subagents' left out), newest first."""
    found: dict[str, Conversation] = {}
    for home in homes if homes is not None else default_homes():
        home = Path(home)
        for conversation in _editor_conversations(home) + _cli_conversations(home):
            known = found.get(conversation.id)
            if known is None or conversation.updated_at > known.updated_at:
                found[conversation.id] = conversation
    return sorted(found.values(), key=lambda c: c.updated_at, reverse=True)


def parse(conversation: Conversation) -> ExternalSession:
    session = ExternalSession(agent=AGENT, source_id=conversation.id, path=conversation.path,
                              cwd=conversation.cwd, title=conversation.title)
    if conversation.in_editor:
        _parse_editor(conversation, session)
    else:
        _parse_cli(conversation, session)
    if not session.title and session.turns:
        session.title = session.turns[0].user_text.strip().splitlines()[0][:80]
        session.title_is_fallback = True
    return session


def _stamp(path: Path) -> Optional[tuple]:
    """The store's state: its file's and its write-ahead log's size and time."""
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


#: What each chat said of its turn when last read: (its store's state, the activity,
#: when the chat was last written).
_doing: dict[tuple[str, str], tuple[tuple, Optional[Activity], float]] = {}
_doing_lock = threading.Lock()


def activity(conversation: Union[Conversation, Path, str]) -> Optional[Activity]:
    """What the chat is doing now in Cursor, None when no turn runs. A path is a
    ``cursor-agent`` chat's ``store.db``, or the editor's ``state.vscdb#<chat id>``."""
    if isinstance(conversation, Conversation):
        path, cid = Path(conversation.path), conversation.id if conversation.in_editor else ""
    else:
        text = str(conversation)
        head, _, cid = text.rpartition("#")
        path = Path(head) if head and head.endswith(".vscdb") else Path(text)
        cid = cid if head.endswith(".vscdb") else ""
    if path.name != STORE and not cid:
        return None
    stamp = _stamp(path)
    if stamp is None:
        return None
    key = (str(path), cid)
    with _doing_lock:
        known = _doing.get(key)
        if known is None or known[0] != stamp:
            try:
                found, written = _editor_activity(path, cid) if cid else _cli_activity(path)
            except sqlite3.Error:
                _log.debug("Cursor's store %s not read", path, exc_info=True)
                return known[1] if known else None
            known = (stamp, found, written)
            _doing[key] = known
    _stamp_, found, written = known
    if found is None or time.time() - written > QUIET_SECONDS:
        return None
    return found
