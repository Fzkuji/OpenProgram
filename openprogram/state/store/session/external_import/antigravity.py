"""Read Google Antigravity's conversations: the desktop app's and its ``agy`` command's.

Both keep a conversation the same way, in their own data folder: the app in
``~/.gemini/antigravity`` (Insiders in ``antigravity-insiders``), ``agy`` in
``~/.gemini/antigravity-cli``. What was said is written in plain text as
``brain/<conversation id>/.system_generated/logs/transcript_full.jsonl``,
one line a step, appended as the conversation goes (a step written again,
as when it finishes, counts as written last, where it was first written):

    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
     "status": "DONE", "created_at": "…Z",
     "content": "<USER_REQUEST>\\nread a.txt\\n</USER_REQUEST>\\n<ADDITIONAL_METADATA>…",
     "media": [{"mime_type": "image/png", "uri": "/…/media_….jpg"}]}
    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "model": "…",
     "thinking": "…", "content": "…", "tool_calls": [{"name": "run_command", "args": {…}}]}
    {"step_index": 2, "source": "MODEL", "type": "GENERIC",
     "content": "Created At: …\\nCompleted At: …\\n<the tool's result>"}

The model's steps after a ``PLANNER_RESPONSE`` are the results of its tool
calls, one each, in order; ``SYSTEM`` steps are Antigravity's own notices.
The conversation's name and folder are its row of
``conversation_summaries.db`` beside ``brain/`` (``title``, ``preview``,
``workspace_uris``); a row with a ``parent_conversation_id`` is a subagent's,
read as part of its parent, not on its own. As magpie reads them
(``internal/sessions/agy.go``, ``antigravity_app.go``).

A subagent's conversation (its row names the conversation that started it,
``parent_conversation_id``; a subagent's subagent names its own) is read
into the conversation at the top of the chain, as magpie files it
(``agyFold``): what it did and said becomes the result of the call that
started it (``invoke_subagent``, ``browser_subagent``: the call whose result
names its id, else the last such call before it began).

A document Antigravity writes for the person (an "artifact": a file in
``brain/<id>/`` beside its ``<name>.metadata.json``) is shown in the reply,
as it reads now, after the last call that wrote it.

A turn runs while its last step is the person's message, a tool's result,
or a ``PLANNER_RESPONSE`` whose tool calls are not all answered, and while
a subagent it started still runs (``activity``); a reply with no tool call
ends it.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlparse

from openprogram.state.store.appended_lines import FileMark, read_new

from .model import ANTIGRAVITY, Activity, ExternalSession, ToolBlock, Turn
from .timeparse import parse_timestamp

_log = logging.getLogger(__name__)

TRANSCRIPT = Path(".system_generated") / "logs" / "transcript_full.jsonl"
#: An open turn counts as running this long after the transcript's last write.
QUIET_SECONDS = 600.0
#: A picture the person sent is kept with the message up to this size.
PICTURE_BYTES = 8 << 20
#: A document Antigravity wrote is shown in the reply up to this size.
ARTIFACT_BYTES = 256 << 10
#: The calls that start a subagent (``send_message`` goes on with one).
SPAWNS = ("invoke_subagent", "browser_subagent", "send_message")


def default_homes() -> list[Path]:
    """The data folders Antigravity keeps conversations in: the app's, Insiders', ``agy``'s."""
    if os.environ.get("ANTIGRAVITY_HOME"):
        return [Path(os.environ["ANTIGRAVITY_HOME"])]
    gemini = Path.home() / ".gemini"
    return [gemini / "antigravity", gemini / "antigravity-insiders", gemini / "antigravity-cli"]


@dataclass
class Conversation:
    id: str
    path: Path
    cwd: Optional[str]
    title: str
    updated_at: float
    #: The subagents' conversations under this one (a subagent's subagent too).
    subagents: list["Conversation"] = field(default_factory=list)
    #: A subagent's name (``agent_name``).
    agent_name: str = ""


def _summaries(home: Path) -> dict[str, dict[str, Any]]:
    db = home / "conversation_summaries.db"
    if not db.is_file():
        return {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return {}
    try:
        # Older versions wrote no parent_conversation_id or agent_name: read without them.
        have = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)")}
        extra = [c if c in have else "''" for c in ("parent_conversation_id", "agent_name")]
        rows = con.execute("SELECT conversation_id, title, preview, last_modified_time, workspace_uris, "
                           f"{extra[0]}, {extra[1]} FROM conversation_summaries").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    found = {}
    for cid, title, preview, modified, uris, parent, agent in rows:
        found[str(cid)] = {"title": str(title or preview or ""), "updated_at": parse_timestamp(modified) or 0.0,
                           "cwd": _folder(uris), "parent": str(parent or ""), "agent": str(agent or "")}
    return found


def _folder(uris: Any) -> Optional[str]:
    """The first local folder of a row's ``workspace_uris``."""
    try:
        listed = json.loads(uris) if isinstance(uris, str) and uris else []
    except json.JSONDecodeError:
        return None
    for uri in listed if isinstance(listed, list) else []:
        parsed = urlparse(str(uri))
        if parsed.scheme == "file" and parsed.path:
            return unquote(parsed.path)
    return None


def conversations(homes: Optional[list[Path]] = None) -> list[Conversation]:
    """Every conversation the person had in Antigravity, newest first; each subagent's
    under the conversation at the top of its chain."""
    found: dict[str, Conversation] = {}
    for home in homes if homes is not None else default_homes():
        home = Path(home)
        if not (home / "brain").is_dir():
            continue
        rows = _summaries(home)
        here: dict[str, Conversation] = {}
        for folder in (home / "brain").iterdir():
            path = folder / TRANSCRIPT
            row = rows.get(folder.name) or {}
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            here[folder.name] = Conversation(folder.name, path, row.get("cwd"), row.get("title") or "",
                                             max(mtime, float(row.get("updated_at") or 0)),
                                             agent_name=row.get("agent") or "")
        tops: dict[str, Conversation] = {}
        for cid, conversation in here.items():
            root = _root(cid, rows, here)
            if root == cid:
                tops[cid] = conversation
        for cid, conversation in here.items():
            root = _root(cid, rows, here)
            if root != cid and root in tops:
                top = tops[root]
                top.subagents.append(conversation)
                top.updated_at = max(top.updated_at, conversation.updated_at)
        for cid, conversation in tops.items():
            conversation.subagents.sort(key=lambda c: _first_time(c.path))
            known = found.get(cid)
            if known is None or conversation.updated_at > known.updated_at:
                found[cid] = conversation
    return sorted(found.values(), key=lambda c: c.updated_at, reverse=True)


def _root(cid: str, rows: dict[str, dict[str, Any]], here: dict[str, Any]) -> str:
    """The conversation at the top of ``cid``'s chain of parents (itself when it has none
    here); a chain that comes round is its own top."""
    root = cid
    for _ in range(64):
        up = (rows.get(root) or {}).get("parent") or ""
        if not up or up not in here:
            return root
        if up == cid:
            return cid
        root = up
    return cid


def _first_time(path: Path) -> float:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            first = json.loads(fh.readline() or "{}")
    except (OSError, json.JSONDecodeError):
        return 0.0
    return (parse_timestamp(first.get("created_at")) if isinstance(first, dict) else None) or 0.0


def _steps(lines) -> tuple[list[int], dict[int, dict[str, Any]]]:
    order: list[int] = []
    steps: dict[int, dict[str, Any]] = {}
    for raw in lines:
        try:
            step = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(step, dict):
            continue
        try:
            index = int(step.get("step_index"))
        except (TypeError, ValueError):
            continue
        if index not in steps:
            order.append(index)
        steps[index] = step
    return order, steps


def _read_steps(path: Path) -> tuple[list[int], dict[int, dict[str, Any]]]:
    with open(path, encoding="utf-8", errors="replace") as fh:
        return _steps(fh)


def request_text(content: Any) -> str:
    """What the person typed: the ``<USER_REQUEST>`` Antigravity wraps it in."""
    text = str(content or "")
    if "<USER_REQUEST>" not in text:
        return text.strip()
    request = text.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
    return request.strip()


def _result(content: Any) -> str:
    """A tool's result, without the times Antigravity heads it with."""
    lines = str(content or "").split("\n")
    while lines and lines[0].startswith(("Created At:", "Completed At:")):
        lines.pop(0)
    return "\n".join(lines).strip()


def _pictures(media: Any) -> list[tuple[str, str, Optional[str]]]:
    found = []
    for item in media if isinstance(media, list) else []:
        if not isinstance(item, dict):
            continue
        path = Path(str(item.get("uri") or ""))
        data = ""
        try:
            if path.is_file() and path.stat().st_size <= PICTURE_BYTES:
                data = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError:
            pass
        found.append((data, str(item.get("mime_type") or "image/png") if data else "", "[image]"))
    return found


def _is_tool_result(step: dict[str, Any]) -> bool:
    return step.get("source") == "MODEL" and step.get("type") != "PLANNER_RESPONSE"


def turn_id(step_index: int) -> str:
    """A turn's id: the step of the person's message that opens it. The engine here
    (``runtime.harnesses.antigravity``) keeps the ids of the turns it ran."""
    return f"step:{step_index}"


def _turns(path: Path, prompts: tuple[str, ...] = ("USER_EXPLICIT",)) -> list[Turn]:
    """The turns of one transcript; ``prompts`` are the sources whose message opens one
    (a subagent's prompt is its parent's asking, not the person's)."""
    order, steps = _read_steps(path)
    turns: list[Turn] = []
    turn: Optional[Turn] = None
    pending: list[ToolBlock] = []
    for index in order:
        step = steps[index]
        ts = parse_timestamp(step.get("created_at"))
        if step.get("type") == "USER_INPUT" and (step.get("source") in prompts or "*" in prompts):
            images = _pictures(step.get("media"))
            text = request_text(step.get("content"))
            text = "\n\n".join(p for p in [text] + [place for _, _, place in images if place] if p)
            if not text:
                continue
            turn = Turn(user_text=text, timestamp=ts, ended_at=ts, images=images, turn_id=turn_id(index))
            turns.append(turn)
            pending = []
        elif turn is None:
            continue
        elif step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE":
            turn.model = str(step.get("model") or turn.model)
            if step.get("thinking"):
                turn.blocks.append({"type": "thinking", "text": str(step["thinking"])})
            if step.get("content"):
                turn.blocks.append({"type": "text", "text": str(step["content"])})
            pending = []
            for k, call in enumerate(step.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                tool = ToolBlock(call_id=f"{index}:{k}", name=str(call.get("name") or "tool"),
                                 arguments=call.get("args"), timestamp=ts)
                turn.blocks.append(tool)
                pending.append(tool)
            turn.ended_at = ts or turn.ended_at
        elif _is_tool_result(step):
            if pending:
                pending.pop(0).result = _result(step.get("content"))
            turn.ended_at = ts or turn.ended_at
    return turns


def _report(sub: Conversation, turns: list[Turn]) -> str:
    """What a subagent did and said, as the result of the call that started it."""
    lines = [f"**{sub.agent_name or sub.title or 'Subagent'}**"]
    for turn in turns:
        if len(turns) > 1:
            lines.append(f"\n> {turn.user_text.strip().splitlines()[0][:200]}")
        done = []
        for block in turn.blocks:
            if isinstance(block, ToolBlock):
                done.append(f"- {block.name}" + (f": {_gist(block.arguments)}" if _gist(block.arguments) else ""))
        if done:
            lines.append("\n".join(done))
        said = turn.reply_text()
        if said:
            lines.append(said)
    return "\n\n".join(lines)


def _gist(arguments: Any) -> str:
    """A call's first short argument: the path read, the command run."""
    if not isinstance(arguments, dict):
        return ""
    for key in ("Path", "AbsolutePath", "TargetFile", "CommandLine", "query", "Url", "url", "Prompt", "Task"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            first = value.strip().splitlines()[0]
            return first[:160] + ("…" if len(first) > 160 else "")
    return ""


def _fold(turns: list[Turn], subagents: list[Conversation]) -> None:
    """Each subagent's work as the result of the call that started it."""
    calls = [(turn, block) for turn in turns for block in turn.blocks if isinstance(block, ToolBlock)]
    taken: set[int] = set()
    for sub in subagents:
        sub_turns = _turns(sub.path, prompts=("*",))
        if not sub_turns:
            continue
        began = sub_turns[0].timestamp or _first_time(sub.path)
        home = next((k for k, (_, b) in enumerate(calls) if k not in taken and sub.id in str(b.result or "")), None)
        if home is None:
            home = next((k for k in range(len(calls) - 1, -1, -1)
                         if k not in taken and calls[k][1].name in SPAWNS
                         and (calls[k][1].timestamp or 0) <= (began or float("inf"))), None)
        report = _report(sub, sub_turns)
        if home is not None:
            taken.add(home)
            block = calls[home][1]
            block.result = "\n\n".join(p for p in [str(block.result or "").strip(), report] if p)
            continue
        owner = next((t for t in reversed(turns) if (t.timestamp or 0) <= (began or float("inf"))), None)
        if owner is None:
            continue
        owner.blocks.append(ToolBlock(call_id=f"subagent:{sub.id}", name="invoke_subagent",
                                      arguments={"Prompt": sub_turns[0].user_text}, result=report,
                                      timestamp=began))


def _artifacts(folder: Path, turns: list[Turn]) -> None:
    """Each document Antigravity wrote for the person, as it reads now, after the last call
    that wrote it."""
    for meta in sorted(folder.glob("*.metadata.json")):
        path = meta.with_name(meta.name[: -len(".metadata.json")])
        try:
            if not path.is_file() or path.stat().st_size > ARTIFACT_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        last = None
        for turn in turns:
            for k, block in enumerate(turn.blocks):
                if isinstance(block, ToolBlock) and isinstance(block.arguments, dict) and any(
                        str(block.arguments.get(key) or "") == str(path)
                        for key in ("Path", "TargetFile", "AbsolutePath")):
                    last = (turn, k)
        if last is None:
            continue
        turn, k = last
        turn.blocks.insert(k + 1, {"type": "text", "text": f"**{path.name}**\n\n{text}"})


def parse(conversation: Conversation) -> ExternalSession:
    session = ExternalSession(agent=ANTIGRAVITY, source_id=conversation.id, path=conversation.path,
                              cwd=conversation.cwd, title=conversation.title)
    session.turns = _turns(conversation.path)
    _fold(session.turns, conversation.subagents)
    _artifacts(conversation.path.parents[2], session.turns)
    session.model = next((t.model for t in reversed(session.turns) if t.model), "")
    if not session.title and session.turns:
        session.title = session.turns[0].user_text.strip().splitlines()[0][:80]
    return session


class _Tail:
    """What a transcript's newest steps say of its turn, kept as it grows."""

    def __init__(self, prompts: tuple[str, ...] = ("USER_EXPLICIT",)) -> None:
        self.prompts = prompts
        self.mark: Optional[FileMark] = None
        self.order: list[int] = []
        self.steps: dict[int, dict[str, Any]] = {}
        self.written = 0.0
        #: Steps before the last turn's are let go; one of those written again stays out.
        self.floor = -1

    def activity(self) -> Optional[Activity]:
        since: Optional[float] = None
        open_turn = False
        waiting: list[str] = []
        for index in self.order:
            step = self.steps[index]
            if step.get("type") == "USER_INPUT" and (step.get("source") in self.prompts or "*" in self.prompts):
                open_turn, waiting = True, []
                since = parse_timestamp(step.get("created_at"))
            elif step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE":
                waiting = [str(c.get("name") or "tool") for c in step.get("tool_calls") or [] if isinstance(c, dict)]
                if not waiting and step.get("status", "DONE") == "DONE":
                    open_turn = False
            elif _is_tool_result(step) and waiting:
                waiting.pop(0)
        if not open_turn:
            return None
        if waiting:
            return Activity("tool", waiting[0], since)
        return Activity("thinking", None, since)


class LiveTranscripts:
    """The transcripts followed, each read only as it grows."""

    def __init__(self) -> None:
        self._tails: dict[str, _Tail] = {}
        self._lock = threading.Lock()

    def activity(self, path: Path, prompts: tuple[str, ...] = ("USER_EXPLICIT",)) -> Optional[Activity]:
        key = str(path)
        with self._lock:
            tail = self._tails.get(key) or _Tail(prompts)
            read = read_new(key, tail.mark)
            if read is not None:
                if read.restarted:
                    tail = _Tail(prompts)
                order, steps = _steps(read.lines)
                for index in order:
                    if index < tail.floor:
                        continue
                    if index not in tail.steps:
                        tail.order.append(index)
                    tail.steps[index] = steps[index]
                # Only the last turn's steps say what it does.
                starts = [k for k, i in enumerate(tail.order)
                          if tail.steps[i].get("type") == "USER_INPUT"]
                if starts and starts[-1] > 0:
                    for index in tail.order[:starts[-1]]:
                        tail.steps.pop(index, None)
                    tail.order = tail.order[starts[-1]:]
                    tail.floor = tail.order[0]
                tail.mark = read.mark
                try:
                    tail.written = path.stat().st_mtime
                except OSError:
                    pass
            self._tails[key] = tail
        if time.time() - tail.written > QUIET_SECONDS:
            return None
        return tail.activity()


#: The transcripts followed by this Worker.
transcripts = LiveTranscripts()


def activity(conversation: Conversation) -> Optional[Activity]:
    """What the conversation is doing now: its own turn, else a subagent it started that
    still runs (shown as the subagent at work)."""
    own = transcripts.activity(conversation.path)
    if own is not None:
        return own
    for sub in reversed(conversation.subagents):
        doing = transcripts.activity(sub.path, prompts=("*",))
        if doing is not None:
            return Activity("tool", sub.agent_name or "invoke_subagent", doing.since)
    return None
