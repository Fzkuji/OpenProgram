"""Read Codex rollouts (``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``).

A rollout is append-only: ``session_meta`` first, then ``response_item``
records (messages, reasoning, tool calls and their outputs) interleaved
with ``event_msg`` / ``turn_context`` bookkeeping. Compaction appends a
``compacted`` record but leaves the earlier items in place, and a fork
writes a new file, so the file in order is the conversation.

User messages also carry Codex's own context (environment, AGENTS.md,
app context) as separate content blocks; those are dropped. Thread
titles are not in the rollout — Codex keeps them in
``session_index.jsonl`` next to the sessions directory.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator, Optional

from . import _fast_json
from ._media_guard import document_label
from .model import CODEX, Candidate, ExternalSession, ToolBlock, Turn, changed, is_control
from .sanitize import clean_block_text, image_label, is_command
from .timeparse import fallback_title, last_message_time, parse_timestamp

_TOOL_CALLS = {"function_call", "custom_tool_call", "local_shell_call", "web_search_call"}
_TOOL_OUTPUTS = {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}

_PEEK_BYTES = 4096
_DISCARD_CHUNK = 262144
_WS_OPEN = re.compile(rb"[ \t\r\n]*\{[ \t\r\n]*")
_COLON = re.compile(rb"[ \t\r\n]*:[ \t\r\n]*")
_NEXT_MEMBER = re.compile(rb"[ \t\r\n]*([,}])[ \t\r\n]*")
_JSON_STRING = re.compile(rb'"[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})[^"\\\x00-\x1f]*)*"')
_JSON_SCALAR = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|true|false|null")
_FAST_ENVELOPE = re.compile(
    rb'[ \t\r\n]*\{[ \t\r\n]*'
    rb'(?:"timestamp"[ \t\r\n]*:[ \t\r\n]*"[^"\\\x00-\x1f]*"[ \t\r\n]*,[ \t\r\n]*)?'
    rb'(?:"ordinal"[ \t\r\n]*:[ \t\r\n]*(?:0|[1-9][0-9]*)[ \t\r\n]*,[ \t\r\n]*)?'
    rb'"type"[ \t\r\n]*:[ \t\r\n]*"([^"\\\x00-\x1f]*)"[ \t\r\n]*'
    rb'(?:'
    rb'\}|'
    rb',[ \t\r\n]*"payload"[ \t\r\n]*:[ \t\r\n]*\{[ \t\r\n]*()'
    rb'(?:"type"[ \t\r\n]*:[ \t\r\n]*"([^"\\\x00-\x1f]*)"[ \t\r\n]*[,}])?'
    rb'|,'
    rb')'
)
_COMPLEX_TYPES = frozenset({"event_msg", "response_item"})
_FOLD_TOP_TYPES = frozenset({"session_meta", "turn_context", "event_msg", "response_item"})
_FOLD_EVENT_TYPES = frozenset({"thread_rolled_back", "task_started", "turn_started"})
_LIVE_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "local_shell_call"})
_LIVE_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output"})


def _decode_json_string(raw: bytes, start: int, end: int) -> Optional[str]:
    if end - start > _PEEK_BYTES:
        return None
    token = raw[start:end]
    if b"\\" not in token:
        try:
            return token[1:-1].decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        value = _fast_json.loads(token)
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, str) else None


def _skip_json_scalar(raw: bytes, pos: int, end: int) -> int:
    if pos >= end:
        return -1
    match = _JSON_STRING.match(raw, pos, end) if raw[pos] == 0x22 else _JSON_SCALAR.match(raw, pos, end)
    return match.end() if match is not None else -1


def _ends_with_brace(raw: bytes) -> bool:
    idx = len(raw) - 1
    while idx >= 0 and raw[idx] in (0x20, 0x09, 0x0A, 0x0D):
        idx -= 1
    return idx >= 0 and raw[idx] == 0x7D


def _peek_payload_type(raw: bytes, payload_pos: int, end: int) -> Optional[str]:
    pos = payload_pos
    while pos < end:
        if raw[pos] == 0x7D:
            return None
        km = _JSON_STRING.match(raw, pos, end)
        if km is None:
            return None
        key = _decode_json_string(raw, km.start(), km.end())
        if key is None:
            return None
        cm = _COLON.match(raw, km.end(), end)
        if cm is None:
            return None
        pos = cm.end()
        if key == "type":
            vm = _JSON_STRING.match(raw, pos, end)
            if vm is None or _NEXT_MEMBER.match(raw, vm.end(), end) is None:
                return None
            return _decode_json_string(raw, vm.start(), vm.end())
        pos = _skip_json_scalar(raw, pos, end)
        if pos < 0:
            return None
        nm = _NEXT_MEMBER.match(raw, pos, end)
        if nm is None or nm.group(1) == b"}":
            return None
        pos = nm.end()
    return None


def _peek_record_kind(raw: bytes, *, limit: int = _PEEK_BYTES) -> Optional[tuple[str, Optional[str], int]]:
    """Classify a rollout JSONL line from its leading bytes using exact RFC 8259 grammar.

    Returns ``(top_type, payload_type, payload_pos)``, or ``None`` when unusual key order or
    syntax requires falling back to ``_fast_json.loads``.
    """
    end = min(len(raw), limit)
    fast = _FAST_ENVELOPE.match(raw, 0, end)
    if fast is not None:
        try:
            top_type = fast.group(1).decode("utf-8")
        except UnicodeDecodeError:
            return None
        if top_type not in _COMPLEX_TYPES:
            return top_type, None, -1
        if fast.group(3) is not None:
            try:
                return top_type, fast.group(3).decode("utf-8"), fast.start(2)
            except UnicodeDecodeError:
                return None
        if fast.group(2) is not None:
            payload_pos = fast.start(2)
            payload_type = _peek_payload_type(raw, payload_pos, end)
            return (top_type, payload_type, payload_pos) if payload_type is not None else None
    om = _WS_OPEN.match(raw, 0, end)
    if om is None:
        return None
    pos = om.end()
    top_type: Optional[str] = None
    while pos < end:
        if raw[pos] == 0x7D:
            return None
        km = _JSON_STRING.match(raw, pos, end)
        if km is None:
            return None
        key = _decode_json_string(raw, km.start(), km.end())
        if key is None:
            return None
        cm = _COLON.match(raw, km.end(), end)
        if cm is None:
            return None
        pos = cm.end()
        if key == "type":
            vm = _JSON_STRING.match(raw, pos, end)
            if vm is None:
                return None
            nm = _NEXT_MEMBER.match(raw, vm.end(), end)
            if nm is None:
                return None
            top_type = _decode_json_string(raw, vm.start(), vm.end())
            if top_type is None:
                return None
            if top_type not in _COMPLEX_TYPES:
                return top_type, None, -1
            if nm.group(1) == b"}":
                return None
            pos = nm.end()
            continue
        if key == "payload":
            if top_type is None:
                return None
            pm = _WS_OPEN.match(raw, pos, end)
            if pm is None:
                return None
            payload_pos = pm.end()
            payload_type = _peek_payload_type(raw, payload_pos, end)
            if payload_type is None:
                return None
            return top_type, payload_type, payload_pos
        pos = _skip_json_scalar(raw, pos, end)
        if pos < 0:
            return None
        nm = _NEXT_MEMBER.match(raw, pos, end)
        if nm is None or nm.group(1) == b"}":
            return None
        pos = nm.end()
    return None


def _peek_tool_activity(
    raw: bytes, payload_type: str, payload_pos: int, *, complete: bool = True
) -> Optional[tuple[str, str, str]]:
    """Extract ``("call", call_id, name)`` or ``("output", call_id, "")`` from ``response_item``
    payload bytes without decoding large ``output`` or ``arguments`` payloads.

    When ``complete`` is False, ``raw`` is only a leading prefix of the line; the caller is
    responsible for verifying that the full line ends with ``}`` and ``\\n``. Returns ``None`` on
    any unusual shape so the caller safely falls back to reading/parsing the full line.
    """
    if complete and not _ends_with_brace(raw):
        return None
    end = len(raw)
    pos = payload_pos
    is_output = payload_type in _LIVE_OUTPUT_TYPES
    is_local_shell = payload_type == "local_shell_call"
    call_id: Optional[str] = None
    fallback_id: Optional[str] = None
    name: Optional[str] = "shell" if is_local_shell else None

    while pos < end:
        if raw[pos] == 0x7D:
            break
        km = _JSON_STRING.match(raw, pos, end)
        if km is None:
            return None
        key = _decode_json_string(raw, km.start(), km.end())
        if key is None:
            return None
        cm = _COLON.match(raw, km.end(), end)
        if cm is None:
            return None
        pos = cm.end()

        if key == "call_id":
            vm = _JSON_STRING.match(raw, pos, end)
            if vm is None:
                return None
            val = _decode_json_string(raw, vm.start(), vm.end())
            if not val:
                return None
            call_id = val
            pos = vm.end()
        elif not is_output and key == "id":
            if pos < end and raw[pos] == 0x22:
                vm = _JSON_STRING.match(raw, pos, end)
                if vm is None:
                    return None
                val = _decode_json_string(raw, vm.start(), vm.end())
                if val is None:
                    return None
                fallback_id = val
                pos = vm.end()
            elif pos + 4 <= end and raw[pos:pos + 4] == b"null":
                fallback_id = ""
                pos += 4
            else:
                return None
        elif not is_output and not is_local_shell and key == "name":
            if pos < end and raw[pos] == 0x22:
                vm = _JSON_STRING.match(raw, pos, end)
                if vm is None:
                    return None
                val = _decode_json_string(raw, vm.start(), vm.end())
                if val is None:
                    return None
                name = val or "tool"
                pos = vm.end()
            elif pos + 4 <= end and raw[pos:pos + 4] == b"null":
                name = "tool"
                pos += 4
            else:
                return None
        else:
            pos = _skip_json_scalar(raw, pos, end)
            if pos < 0:
                return None

        nm = _NEXT_MEMBER.match(raw, pos, end)
        if nm is None:
            return None
        if is_output and call_id is not None:
            return ("output", call_id, "")
        if not is_output and call_id is not None and name is not None:
            return ("call", call_id, name)
        if nm.group(1) == b"}":
            if is_output:
                return ("output", call_id or "", "")
            return ("call", call_id or fallback_id or "", name if name is not None else "tool")
        pos = nm.end()
    return None


def _skip_fold_record(raw: bytes) -> bool:
    peeked = _peek_record_kind(raw)
    if peeked is None:
        return False
    top_type, payload_type, _ = peeked
    if top_type not in _FOLD_TOP_TYPES:
        return True
    if top_type == "event_msg" and payload_type is not None and payload_type not in _FOLD_EVENT_TYPES:
        return True
    return False


def default_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def discover(home: Optional[Path] = None) -> list[Path]:
    root = (home or default_home()) / "sessions"
    if not root.is_dir():
        return []
    return sorted(p for p in [*root.glob("**/rollout-*.jsonl"), *root.glob("**/rollout-*.jsonl.zst")]
                  if p.is_file())


def session_index_titles(home: Optional[Path] = None) -> dict[str, str]:
    """Thread id → explicit title from ``session_index.jsonl`` (the latest rename wins)."""
    titles: dict[str, str] = {}
    index = (home or default_home()) / "session_index.jsonl"
    try:
        with open(index, "rb") as fh:
            for line in fh:
                try:
                    row = _fast_json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(row, dict) and row.get("id") and str(row.get("thread_name") or "").strip():
                    titles[row["id"]] = row["thread_name"].strip()
    except OSError:
        pass
    return titles


def thread_titles(home: Optional[Path] = None) -> dict[str, str]:
    """Thread id → the canonical name Codex shows for it across its state DB, catalog, and index."""
    from . import codex_threads

    return codex_threads.canonical_titles(Path(home or default_home()))


def open_rollout(path: Path):
    """A rollout as text; Codex zstd-compresses older ones (``.jsonl.zst``)."""
    if path.suffix == ".zst":
        import io
        import zstandard
        raw = open(path, "rb")
        reader = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True, closefd=True)
        return io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def rollout_file(path: Path) -> Optional[Path]:
    """The rollout Codex's state names, or its compressed form."""
    if path.is_file():
        return path
    packed = path.with_name(path.name + ".zst")
    return packed if packed.is_file() else None


def _open_rollout_bytes(path: Path):
    """A rollout as a buffered binary stream; Codex zstd-compresses older ones."""
    if path.suffix == ".zst":
        import io
        import zstandard
        raw = open(path, "rb")
        try:
            reader = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True, closefd=True)
            return io.BufferedReader(reader)
        except BaseException:
            raw.close()
            raise
    return open(path, "rb", buffering=_DISCARD_CHUNK)


def _records(path: Path) -> Iterator[dict[str, Any]]:
    seen = 0
    with _open_rollout_bytes(path) as fh:
        while True:
            head = fh.readline(_PEEK_BYTES)
            if not head:
                break
            seen += 1
            if (seen & 255) == 0:
                time.sleep(0)
            if head.endswith(b"\n"):
                if not head.strip() or _skip_fold_record(head):
                    continue
                raw = head
            else:
                if len(head) == _PEEK_BYTES and _skip_fold_record(head):
                    while True:
                        chunk = fh.readline(_DISCARD_CHUNK)
                        if not chunk or chunk.endswith(b"\n"):
                            break
                    continue
                rest = fh.readline()
                raw = head + rest if rest else head
                if len(raw) <= _PEEK_BYTES and (not raw.strip() or _skip_fold_record(raw)):
                    continue
            try:
                record = _fast_json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(record, dict):
                yield record


def _is_subagent(meta: dict[str, Any]) -> bool:
    source = meta.get("source")
    return isinstance(source, dict) and "subagent" in source


def _user_text(content: Any) -> tuple[str, bool, list[tuple[str, str, Optional[str]]]]:
    """(the user's own text, whether it was a slash command, the pictures in order:
    base64 bytes, mime type and the label the text holds for it, None for a second
    picture under one label)."""
    if isinstance(content, str):
        content = [{"type": "input_text", "text": content}]
    parts: list[str] = []
    images: list[tuple[str, str, Optional[str]]] = []
    command = False
    in_image = False
    label: Optional[str] = None  # the open label no picture has taken yet
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        text = block.get("text") or ""
        if kind == "input_image":
            if not in_image:
                parts.append("[image]")
            images.append((*_data_url(block.get("image_url")), label if in_image else "[image]"))
            label = None
            continue
        if kind in ("input_file", "document"):
            parts.append(document_label(block))
            continue
        if kind == "input_audio":
            parts.append("[audio]")
            continue
        if kind != "input_text":
            continue
        opened = image_label(text)
        if opened:
            parts.append(opened)
            in_image, label = True, opened
            continue
        if text.strip() == "</image>":
            in_image, label = False, None
            continue
        cleaned = clean_block_text(text)
        if cleaned:
            parts.append(cleaned)
            command = command or is_command(text)
    return "\n\n".join(parts).strip(), command, images


def _data_url(url: Any) -> tuple[str, str]:
    """(base64 bytes, mime type) of a ``data:`` URL; ("", "") for any other picture."""
    head, _, data = str(url or "").partition(",")
    if not head.startswith("data:") or not head.endswith(";base64") or not data:
        return "", ""
    return data, head[5:-7] or "image/png"


_IMAGE_OUTPUT_TYPES = frozenset({"input_image", "output_image", "image", "image_url", "local_image"})


def _output_text(output: Any) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        parts: list[str] = []
        for b in output:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype in ("input_text", "output_text", "text"):
                text = b.get("text") or ""
                if text:
                    parts.append(text)
            elif btype == "refusal":
                refusal = b.get("refusal") or b.get("text") or ""
                if refusal:
                    parts.append(str(refusal))
            elif btype in _IMAGE_OUTPUT_TYPES:
                parts.append("[image]")
            elif btype in ("input_file", "document"):
                parts.append(document_label(b))
            elif btype == "input_audio":
                parts.append("[audio]")
        return "\n".join(parts)
    if isinstance(output, dict):
        inner = output.get("content") if "content" in output else output.get("output")
        if inner is not None:
            return _output_text(inner)
    return "" if output is None else json.dumps(output, ensure_ascii=False)


def _arguments(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            parsed = _fast_json.loads(raw)
        except ValueError:
            return {"input": raw}
        return parsed if isinstance(parsed, dict) else {"input": raw}
    return raw if isinstance(raw, dict) else {}


def _tool_block(payload: dict[str, Any], ts: Optional[float], fallback_id: str) -> ToolBlock:
    kind = payload.get("type")
    call_id = str(payload.get("call_id") or payload.get("id") or fallback_id)
    if kind == "local_shell_call":
        action = payload.get("action") or {}
        return ToolBlock(call_id, "shell", {"command": action.get("command")}, timestamp=ts)
    if kind == "web_search_call":
        action = payload.get("action") or {}
        return ToolBlock(call_id, "web_search", {k: v for k, v in action.items() if k != "type"},
                         result="", timestamp=ts)
    raw = payload.get("arguments") if kind == "function_call" else payload.get("input")
    return ToolBlock(call_id, str(payload.get("name") or "tool"), _arguments(raw), timestamp=ts)


def _reasoning_text(payload: dict[str, Any]) -> str:
    parts = [s.get("text") or "" for s in payload.get("summary") or [] if isinstance(s, dict)]
    if not any(p.strip() for p in parts):
        parts = [c.get("text") or "" for c in payload.get("content") or [] if isinstance(c, dict)]
    return "\n\n".join(p.strip() for p in parts if p.strip())


def summarize(path: Path, titles: Optional[dict[str, str]] = None) -> Optional[Candidate]:
    """Id, cwd and title from the head of the rollout, recency from the last item."""
    meta: dict[str, Any] = {}
    first_user = ""
    try:
        for record in _records(path):
            payload = record.get("payload") or {}
            if record.get("type") == "session_meta":
                meta = payload
                if _is_subagent(meta):
                    return None
            elif (record.get("type") == "response_item" and payload.get("type") == "message"
                  and payload.get("role") == "user"):
                first_user = _user_text(payload.get("content"))[0]
                if first_user:
                    break
        stat = path.stat()
    except OSError:
        return None
    if not first_user:
        return None
    source_id = str(meta.get("id") or path.stem)
    title = (titles or {}).get(source_id) or fallback_title(first_user)
    return Candidate(
        agent=CODEX, source_id=source_id, path=path, cwd=meta.get("cwd"),
        title=title, updated_at=last_message_time(path, ("response_item",)) or stat.st_mtime,
        size=stat.st_size,
    )


class Fold:
    """The parse of one rollout as a fold over its records, one at a time: :func:`parse` feeds it all of
    them, ``codex_live`` those appended since."""

    def __init__(self, path: Path) -> None:
        self.session = ExternalSession(agent=CODEX, source_id=path.stem, path=path)
        self._turn: Optional[Turn] = None
        #: The calls whose result has not come, each with its turn.
        self._pending: dict[str, tuple[Turn, ToolBlock]] = {}
        self._model = ""
        self._effort = ""
        self._turn_id: Optional[str] = None
        #: For each message Codex counts as a turn, whether it is among those of the session.
        self._asked: list[bool] = []
        #: How many messages the turn ``_turn_id`` has had.
        self._messages = 0
        self._opening = ""

    def feed(self, record: dict[str, Any]) -> None:
        session, turn = self.session, self._turn
        kind = record.get("type")
        payload = record.get("payload") or {}
        ts = parse_timestamp(record.get("timestamp"))
        if kind == "session_meta":
            session.source_id = str(payload.get("id") or session.source_id)
            session.cwd = payload.get("cwd") or session.cwd
            if payload.get("history_base"):
                session.continuation = True
            return
        if kind == "event_msg" and payload.get("type") == "thread_rolled_back":
            count = payload.get("num_turns")
            if type(count) is int and count > 0:
                self._roll_back(count)
            return
        if kind == "turn_context":
            self._model = payload.get("model") or self._model
            effort = payload.get("effort") or payload.get("reasoning_effort")
            if isinstance(effort, str) and effort.strip():
                self._effort = effort.strip()
                session.thinking_effort = self._effort
            self._begin(payload.get("turn_id"))
            return
        if kind == "event_msg" and payload.get("type") in ("task_started", "turn_started"):
            self._begin(payload.get("turn_id"))
            return
        if kind != "response_item":
            return
        item = payload.get("type")
        if item == "message" and payload.get("role") == "user":
            text, command, images = _user_text(payload.get("content"))
            if text:
                if session.turns and is_control(session.turns[-1]):
                    session.turns.pop()
                    self._asked[-1] = False
                self._turn = Turn(user_text=text, timestamp=ts, ended_at=ts, command=command, turn_id=self._turn_id,
                                  images=images, message_id=f"{self._turn_id}:{self._messages}" if self._turn_id else None)
                self._messages += 1
                self._asked.append(True)
                session.turns.append(self._turn)
            return
        if turn is None:
            return
        if ts:
            turn.ended_at = ts
        if self._model:
            turn.model = session.model = self._model
        if item == "message" and payload.get("role") == "assistant":
            text = _output_text(payload.get("content"))
            if text.strip():
                turn.blocks.append({"type": "text", "text": text})
        elif item == "image_generation_call":
            turn.blocks.append({"type": "text", "text": "[image]"})
        elif item == "reasoning":
            text = _reasoning_text(payload)
            if text:
                turn.blocks.append({"type": "thinking", "text": text})
        elif item in _TOOL_CALLS:
            tool = _tool_block(payload, ts, f"call{len(turn.blocks)}")
            self._pending[tool.call_id] = turn, tool
            turn.blocks.append(tool)
        elif item in _TOOL_OUTPUTS:
            found = self._pending.pop(str(payload.get("call_id") or ""), None)
            if found is not None:
                found[1].result = _output_text(payload.get("output"))
                if found[0] is not turn:
                    changed(session, found[0])

    def _begin(self, turn_id: Optional[str]) -> None:
        if turn_id and turn_id != self._turn_id:
            self._turn_id, self._messages = turn_id, 0

    def _roll_back(self, count: int) -> None:
        session = self.session
        session.rolled_back = True
        taken = sum(self._asked[-count:])
        del self._asked[-count:]
        if taken > len(session.turns) and session.first:
            session.first = -1      # turns that were let go are the last ones now
        elif taken:
            del session.turns[-taken:]
            del session.chain[len(session.turns) + 1:]
        self._turn = self._turn_id = None
        self._pending.clear()

    def view(self, titles: Optional[dict[str, str]] = None) -> ExternalSession:
        """The session as read so far."""
        session = self.session
        if not session.first:
            first = next((turn for turn in session.turns if not is_control(turn)), None)
            self._opening = first.user_text if first is not None else ""
        explicit = (titles or {}).get(session.source_id) or ""
        session.title = explicit or fallback_title(self._opening)
        session.title_is_fallback = not explicit
        if session.turns and is_control(session.turns[-1]):
            return replace(session, turns=session.turns[:-1])
        return session


def parse(path: Path, titles: Optional[dict[str, str]] = None) -> ExternalSession:
    fold = Fold(path)
    for record in _records(path):
        fold.feed(record)
    return fold.view(titles)
