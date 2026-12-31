"""Read DeepSeek Harness conversations (``~/.dsh``).

The DeepSeek Harness app lists its conversations by workspace in
``storages/workspace.json`` (the archived ones apart); each conversation's
log is ``sessions/<workspace slug>/<id>/session.v4.jsonl.zstd``, a
zstd-compressed event log (``@deepseek-ai/dsh-session``): a header line,
then events ``{type, seq, time, data}``. A turn opens with
``turn/start``; the person's message is the ``user/message`` whose
``source.kind`` is ``user`` (others are context the harness injected);
``assistant/message`` holds a step's reasoning, text and tool-call blocks,
and ``tool/result`` the result of a call. ``session/title`` names the
conversation and ``model/selection`` its model. A turn's ``turn_id`` is the
id of its last assistant message, which the ACP session's updates carry
too: a turn OpenProgram ran in the session is known by it.

A turn runs from ``turn/start`` to ``turn/end``; a ``tool-call`` block with
no ``tool/result`` yet is a tool running (``activity``). The app appends
each write as a zstd frame of its own, so a log being answered is read
only from the end of the last whole frame read before; one that shrank, or
whose start changed, is read again from the beginning.
"""
from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

from ._media_guard import document_label, media_label
from .model import DEEPSEEK_HARNESS, Activity, ExternalSession, ToolBlock, Turn

_log = logging.getLogger(__name__)

LOG_NAME = "session.v4.jsonl.zstd"
#: An open turn counts as running this long after the log's last write: an app that
#: quit mid-turn never ends it.
QUIET_SECONDS = 600.0


def default_home() -> Path:
    return Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")


@dataclass
class Conversation:
    id: str
    path: Path
    cwd: Optional[str]
    updated_at: float


#: The ``workspace.json`` of each folder as it was last read.
_workspaces: dict[Path, dict[str, Any]] = {}


def conversations(home: Optional[Path] = None) -> list[Conversation]:
    """The app's conversations that are not archived, newest first."""
    home = Path(home or default_home())
    try:
        workspace = json.loads((home / "storages" / "workspace.json").read_text(encoding="utf-8"))
    except OSError:
        return []
    except ValueError:      # being written: what it said before
        workspace = _workspaces.get(home) or {}
    _workspaces[home] = workspace
    archived = set((workspace.get("global") or {}).get("archivedSessionIds") or [])
    wanted: dict[str, Optional[str]] = {}
    for space in ((workspace.get("tables") or {}).get("workspaces") or {}).values():
        for session_id in (space or {}).get("sessionIds") or []:
            if session_id not in archived:
                wanted[session_id] = (space or {}).get("path")
    found = []
    for path in (home / "sessions").glob(f"*/*/{LOG_NAME}"):
        session_id = path.parent.name
        if session_id in wanted:
            found.append(Conversation(session_id, path, wanted[session_id], path.stat().st_mtime))
    found.sort(key=lambda c: c.updated_at, reverse=True)
    return found


def _records(path: Path) -> Iterator[dict[str, Any]]:
    import zstandard
    with open(path, "rb") as fh:
        reader = zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True)
        for line in io.TextIOWrapper(reader, encoding="utf-8", errors="replace"):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record


_IMAGE_BLOCK_TYPES = frozenset({"image", "input_image", "output_image", "image_url"})
_DOCUMENT_BLOCK_TYPES = frozenset({"document", "input_file", "file"})


def _block_media_label(block: dict[str, Any]) -> Optional[str]:
    btype = block.get("type")
    if btype in _IMAGE_BLOCK_TYPES:
        hint = block.get("mimeType") or block.get("mime_type") or block.get("media_type") or "image"
        return media_label(hint)
    if btype in _DOCUMENT_BLOCK_TYPES:
        return document_label(block)
    if btype in ("audio", "input_audio"):
        return "[audio]"
    if btype in ("video", "input_video"):
        return "[video]"
    return None


def _text(content: Any, kind: str = "text") -> str:
    parts: list[str] = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == kind:
            parts.append(str(b.get("text") or ""))
        elif kind == "text" and (label := _block_media_label(b)) is not None:
            parts.append(label)
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def _arguments(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


def parse(conversation: Conversation) -> ExternalSession:
    session = ExternalSession(agent=DEEPSEEK_HARNESS, source_id=conversation.id,
                              path=conversation.path, cwd=conversation.cwd)
    tools: dict[str, ToolBlock] = {}
    model = provider = effort = ""
    turn: Optional[Turn] = None
    for record in _records(conversation.path):
        kind = record.get("type")
        data = record.get("data") or {}
        ts = (record.get("time") or 0) / 1000 or None
        if kind == "session":
            session.cwd = session.cwd or record.get("cwd")
        elif kind == "model/selection" and isinstance(data, dict):
            model = str(data.get("model") or model)
            provider = str(data.get("provider") or provider)
            raw_effort = data.get("reasoningEffort") or data.get("reasoning_effort")
            if isinstance(raw_effort, str) and raw_effort.strip():
                effort = raw_effort.strip()
        elif kind == "session/title" and isinstance(data, dict) and data.get("title"):
            session.title = str(data["title"])
        elif kind == "user/message" and isinstance(data, dict):
            if (data.get("source") or {}).get("kind") != "user":
                continue  # context the harness added, not the person
            text = _text(data.get("content"))
            if not text:
                continue
            turn = Turn(user_text=text, timestamp=ts, ended_at=ts, model=model)
            session.turns.append(turn)
        elif turn is None:
            continue
        elif kind == "assistant/message" and isinstance(data, dict):
            message = data.get("message") or {}
            source = message.get("source") or {}
            turn.model = str(source.get("model") or turn.model or model)
            if message.get("id"):
                turn.turn_id = str(message["id"])
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "reasoning" and block.get("text"):
                    turn.blocks.append({"type": "thinking", "text": block["text"]})
                elif block.get("type") == "text" and block.get("text"):
                    turn.blocks.append({"type": "text", "text": block["text"]})
                elif block.get("type") == "tool-call":
                    tool = ToolBlock(call_id=str(block.get("id") or f"call_{len(tools)}"),
                                     name=str(block.get("name") or "tool"),
                                     arguments=_arguments(block.get("arguments")), timestamp=ts)
                    tools[tool.call_id] = tool
                    turn.blocks.append(tool)
                elif (label := _block_media_label(block)) is not None:
                    turn.blocks.append({"type": "text", "text": label})
            turn.ended_at = ts or turn.ended_at
        elif kind == "tool/result" and isinstance(data, dict):
            for block in (data.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool-result":
                    tool = tools.get(str(block.get("toolCallId")))
                    if tool is not None:
                        tool.result = _text(block.get("content"))
                        tool.is_error = bool(block.get("isError"))
            turn.ended_at = ts or turn.ended_at
    session.model, session.model_provider, session.thinking_effort = model, provider, effort
    if not session.title and session.turns:
        first = session.turns[0].user_text.strip().splitlines()[0]
        session.title = first[:80]
        session.title_is_fallback = True
    return session


class _Doing:
    """What a log said of its turn so far, and where its reading stopped."""

    def __init__(self) -> None:
        self.offset = 0
        self.head = b""
        self.rest = b""
        self.open = False
        self.since: Optional[float] = None
        self.tools: dict[str, str] = {}
        self.written = 0.0

    def feed(self, record: dict[str, Any]) -> None:
        kind = record.get("type")
        data = record.get("data") if isinstance(record.get("data"), dict) else {}
        if kind == "turn/start":
            self.open, self.tools = True, {}
            self.since = (record.get("time") or 0) / 1000 or None
        elif kind == "turn/end":
            self.open, self.tools = False, {}
        elif kind == "assistant/message":
            for block in (data.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool-call":
                    self.tools[str(block.get("id") or "")] = str(block.get("name") or "tool")
        elif kind == "tool/result":
            for block in (data.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool-result":
                    self.tools.pop(str(block.get("toolCallId") or ""), None)

    def read(self, path: Path) -> None:
        """Feed the whole frames written since the last read."""
        import zstandard
        with open(path, "rb") as fh:
            head = fh.read(64)
            if self.offset and head != self.head:
                self.__init__()
            self.head = head
            fh.seek(self.offset)
            data = fh.read()
        at = 0
        while at < len(data):
            frame = zstandard.ZstdDecompressor().decompressobj()
            try:
                text = frame.decompress(data[at:])
            except zstandard.ZstdError:
                break  # a frame being written: read once it is whole
            used = len(data) - at - len(frame.unused_data)
            if not frame.eof or used <= 0:
                break
            at += used
            self.rest += text
            *lines, self.rest = self.rest.split(b"\n")
            for line in lines:
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(record, dict):
                    self.feed(record)
        self.offset += at

    def activity(self) -> Optional[Activity]:
        if not self.open:
            return None
        if self.tools:
            return Activity("tool", next(reversed(self.tools.values())), self.since)
        return Activity("thinking", None, self.since)


#: What each log said of its turn when last read, by path, with its size and time then.
_doing: dict[str, tuple[tuple[int, int], _Doing]] = {}
_doing_lock = threading.Lock()


def activity(path: Path) -> Optional[Activity]:
    """What the conversation whose log is ``path`` is doing now, None when no turn runs."""
    try:
        st = path.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _doing_lock:
        stamped, doing = _doing.get(key) or ((0, 0), _Doing())
        if stamped != stamp:
            if st.st_size < doing.offset:
                doing = _Doing()
            try:
                doing.read(path)
            except Exception:  # noqa: BLE001 - read again from the start on the next change
                _log.debug("DeepSeek Harness log %s not read", path, exc_info=True)
                doing = _Doing()
            doing.written = st.st_mtime
            _doing[key] = (stamp, doing)
    if time.time() - doing.written > QUIET_SECONDS:
        return None
    return doing.activity()
