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
read as part of its parent, not on its own. A conversation with a row and no
transcript (one written before transcripts were, its steps only in its
database) is listed from its row: its title, folder and time, and no turns.
The model of each step is in the conversation's database,
``conversations/<id>.db`` (``antigravity_db``). As magpie reads them
(``internal/sessions/agy.go``, ``antigravity_app.go``, ``calls_agy.go``).

T3 Code runs ``agy`` for each Antigravity instance of its own on that
instance's Google sign-in, with a data folder of its own:
``<T3 Code's folder>/{userdata,dev}/providers/antigravity/<instance>/antigravity-acp``,
T3 Code's folder being ``$T3CODE_HOME`` or ``~/.t3`` (magpie ``t3AgyDirs``).
Those conversations are read as ``agy``'s are.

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
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import _fast_json
from ._media_guard import is_path_within, media_label as _shared_media_label, read_guarded_media

from openprogram.state.files.unchanged import Unchanged
from openprogram.state.store.appended_lines import FileMark, read_new

from . import antigravity_db
from .followed_files import FollowedFiles
from .model import ANTIGRAVITY, Activity, ExternalSession, ToolBlock, Turn
from .timeparse import fallback_title, parse_timestamp, strip_title_file_scaffolding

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
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
#: The notes Antigravity adds after what the person typed.
_NOTES = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SKILL)>[\s\S]*?</\1>")
_SETTINGS_CHANGE_BLOCK = re.compile(r"<USER_SETTINGS_CHANGE>([\s\S]*?)</USER_SETTINGS_CHANGE>")
_MODEL_SELECTION_CHANGE = re.compile(
    r"The user changed setting `Model Selection` from [^\n]+? to ([^\n]+?)(?:\.(?:\s|$)|$)"
)


def default_homes() -> list[Path]:
    """The data folders Antigravity keeps conversations in: the app's, Insiders', ``agy``'s,
    then each of T3 Code's ``agy`` profiles."""
    if os.environ.get("ANTIGRAVITY_HOME"):
        return [Path(os.environ["ANTIGRAVITY_HOME"])]
    gemini = Path.home() / ".gemini"
    return [gemini / "antigravity", gemini / "antigravity-insiders", gemini / "antigravity-cli", *t3_homes()]


def t3_folder() -> Path:
    """T3 Code's folder: ``$T3CODE_HOME`` (a leading ``~`` being home), else ``~/.t3``."""
    base = os.environ.get("T3CODE_HOME") or ""
    return Path(base).expanduser() if base else Path.home() / ".t3"


def t3_homes(base: Optional[Path] = None) -> list[Path]:
    """The data folders of T3 Code's ``agy`` profiles, one per Antigravity instance."""
    base = t3_folder() if base is None else Path(base)
    found = []
    for state in ("userdata", "dev"):
        providers = base / state / "providers" / "antigravity"
        try:
            instances = sorted(p for p in providers.iterdir() if p.is_dir())
        except OSError:
            continue
        found += [p / "antigravity-acp" for p in instances]
    return found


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
    #: True when ``title`` came from ``preview`` or was absent in ``conversation_summaries.db``.
    title_is_fallback: bool = False

    @property
    def row_only(self) -> bool:
        """Listed from its row: ``path`` is its database, there is no transcript to read."""
        return self.path.suffix == ".db"

    @property
    def database(self) -> Path:
        """The conversation's database, ``conversations/<id>.db`` beside ``brain/``."""
        if self.row_only:
            return self.path
        return self.path.parents[4] / "conversations" / f"{self.id}.db"


def _summaries(home: Path) -> dict[str, dict[str, Any]]:
    found = {}
    for cid, row in antigravity_db.summaries(home).items():
        explicit = bool(row["title"].strip())
        if explicit:
            title = row["title"]
        else:
            cleaned_preview = strip_title_file_scaffolding(row["preview"])
            title = fallback_title(cleaned_preview) if cleaned_preview else ""
        found[cid] = {
            **row,
            "title": title,
            "raw_preview": row["preview"],
            "title_is_fallback": not explicit,
            "updated_at": parse_timestamp(row["modified"]) or 0.0,
        }
    return found


def archived_ids(homes: Optional[list[Path]] = None) -> set[str]:
    """Every conversation archived in Antigravity across ``homes``."""
    found: set[str] = set()
    for home in homes if homes is not None else default_homes():
        found |= antigravity_db.archived_ids(Path(home))
    return found


def conversations(homes: Optional[list[Path]] = None) -> list[Conversation]:
    """Every conversation the person had in Antigravity, newest first; each subagent's
    under the conversation at the top of its chain."""
    found: dict[str, Conversation] = {}
    for home in homes if homes is not None else default_homes():
        home = Path(home)
        rows = _summaries(home)
        archived = antigravity_db.archived_ids(home)
        here: dict[str, Conversation] = {}
        try:
            folders = list((home / "brain").iterdir())
        except OSError:
            folders = []
        for idx, folder in enumerate(folders, 1):
            if (idx & 63) == 0:
                time.sleep(0)
            path = folder / TRANSCRIPT
            row = rows.get(folder.name) or {}
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            here[folder.name] = Conversation(folder.name, path, row.get("cwd"), row.get("title") or "",
                                             max(mtime, float(row.get("updated_at") or 0)),
                                             agent_name=row.get("agent") or "",
                                             title_is_fallback=bool(row.get("title_is_fallback", True)))
        # A conversation with a row and its database but no transcript, the person's own
        # (a subagent's is part of its parent's): listed from its row alone (magpie agyFilesIn).
        for cid, row in rows.items():
            db = home / "conversations" / f"{cid}.db"
            if cid in here or row.get("parent") or not _SAFE_ID.fullmatch(cid) or not db.is_file():
                continue
            row_title = row.get("title") or fallback_title(row.get("raw_preview") or "")
            here[cid] = Conversation(cid, db, row.get("cwd"), row_title,
                                     float(row.get("updated_at") or 0) or _mtime(db),
                                     title_is_fallback=bool(row.get("title_is_fallback", True)))
        tops: dict[str, Conversation] = {}
        for cid, conversation in here.items():
            root = antigravity_db.root(cid, rows, here)
            if root == cid and cid not in archived:
                tops[cid] = conversation
        for cid, conversation in here.items():
            root = antigravity_db.root(cid, rows, here)
            if root != cid and root in tops and not conversation.row_only:
                top = tops[root]
                top.subagents.append(conversation)
                top.updated_at = max(top.updated_at, conversation.updated_at)
        for cid, conversation in tops.items():
            conversation.subagents.sort(key=lambda c: _first_time(c.path))
            known = found.get(cid)
            if known is None or conversation.updated_at > known.updated_at:
                found[cid] = conversation
    return sorted(found.values(), key=lambda c: c.updated_at, reverse=True)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_first_time(path: Path) -> float:
    try:
        with open(path, "rb") as fh:
            first_raw = fh.readline().strip()
        first = _fast_json.loads(first_raw) if first_raw else {}
    except (ValueError, UnicodeDecodeError):
        return 0.0
    return (parse_timestamp(first.get("created_at")) if isinstance(first, dict) else None) or 0.0


_first_times = Unchanged(_read_first_time)


def _first_time(path: Path) -> float:
    try:
        return _first_times(path)
    except OSError:
        return 0.0


def _steps(lines) -> tuple[list[int], dict[int, dict[str, Any]]]:
    order: list[int] = []
    steps: dict[int, dict[str, Any]] = {}
    for i, raw in enumerate(lines, 1):
        if (i & 255) == 0:
            time.sleep(0)
        try:
            step = _fast_json.loads(raw)
        except (ValueError, UnicodeDecodeError):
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
    with open(path, "rb") as fh:
        return _steps(fh)


def request_text(content: Any) -> str:
    """What the person typed: the ``<USER_REQUEST>`` Antigravity wraps it in, without the
    notes it adds after it (the time, a settings change, a skill it put in the prompt:
    ``antigravity_db.asked_skills``)."""
    text = str(content or "")
    if "<USER_REQUEST>" not in text:
        return _NOTES.sub("", text).strip()
    request = text.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0]
    return request.strip()


def _result(content: Any) -> str:
    """A tool's result, without the times Antigravity heads it with."""
    lines = str(content or "").split("\n")
    while lines and lines[0].startswith(("Created At:", "Completed At:")):
        lines.pop(0)
    return "\n".join(lines).strip()


def _media_label(item: dict[str, Any]) -> str:
    return _shared_media_label(item)


def _session_root(transcript_path: Path) -> Path:
    """The conversation's own ``brain/<source_id>`` folder for containment checks."""
    if (len(transcript_path.parents) >= 3
            and transcript_path.parent.name == "logs"
            and transcript_path.parents[1].name == ".system_generated"):
        return transcript_path.parents[2]
    return transcript_path.parent


def _pictures(
    media: Any,
    *,
    allowed_roots: tuple[Path, ...] = (),
) -> list[tuple[str, str, Optional[str]]]:
    found = []
    for item in media if isinstance(media, list) else []:
        if not isinstance(item, dict):
            continue
        raw, mime, label = read_guarded_media(
            item.get("uri"),
            allowed_roots=allowed_roots,
            declared_mime=str(item.get("mime_type") or ""),
            max_bytes=PICTURE_BYTES,
            allowed_families=frozenset({"image"}),
        )
        data = base64.b64encode(raw).decode("ascii") if raw else ""
        found.append((data, mime if data else "", label))
    return found


def _is_tool_result(step: dict[str, Any]) -> bool:
    return step.get("source") == "MODEL" and step.get("type") != "PLANNER_RESPONSE"


def turn_id(step_index: int) -> str:
    """A turn's id: the step of the person's message that opens it. The engine here
    (``runtime.harnesses.antigravity``) keeps the ids of the turns it ran."""
    return f"step:{step_index}"


def _model(step: dict[str, Any], index: int, models: dict[int, str]) -> str:
    """A model step's model: the one its conversation's database names for it, else the
    transcript's own when it names a real one (not a ``MODEL_…`` placeholder)."""
    named = str(step.get("model") or "")
    return models.get(index) or ("" if named.startswith("MODEL_") else named)


def settings_model_change(content: Any) -> str:
    """The newly selected model label from Antigravity's ``<USER_SETTINGS_CHANGE>`` block
    outside ``<USER_REQUEST>`` (e.g. ``Gemini Neon (XHigh)``), or ``""``."""
    text = str(content or "")
    # Never inspect text inside <USER_REQUEST> so quoted user prose cannot spoof a model switch.
    if "<USER_REQUEST>" in text:
        before, _, rest = text.partition("<USER_REQUEST>")
        _, _, after = rest.partition("</USER_REQUEST>")
        outside = f"{before}\n{after}"
    else:
        outside = text
    chosen = ""
    for block in _SETTINGS_CHANGE_BLOCK.findall(outside):
        for match in _MODEL_SELECTION_CHANGE.finditer(block):
            candidate = match.group(1).strip()
            if candidate:
                chosen = candidate
    return chosen


def _model_selection(
    step: dict[str, Any],
    index: int,
    models: dict[int, str],
    model_details: dict[int, tuple[str, str]],
) -> tuple[str, Optional[str]]:
    """Canonical ``(model_id, thinking_effort)`` for a model step."""
    detail = model_details.get(index)
    if detail is not None:
        raw_model, raw_label = detail
        return antigravity_db.parse_model_selection(raw_model, raw_label)
    named = str(step.get("model") or "")
    raw = models.get(index) or ("" if named.startswith("MODEL_") else named)
    return antigravity_db.parse_model_selection(raw, "")


def _turns(path: Path, prompts: tuple[str, ...] = ("USER_EXPLICIT",),
           models: Optional[dict[int, str]] = None,
           model_details: Optional[dict[int, tuple[str, str]]] = None,
           selection_out: Optional[list[tuple[str, str]]] = None) -> list[Turn]:
    """The turns of one transcript; ``prompts`` are the sources whose message opens one
    (a subagent's prompt is its parent's asking, not the person's); ``models`` /
    ``model_details`` give each step's model (and display label) from its database."""
    models = models or {}
    model_details = model_details or {}
    order, steps = _read_steps(path)
    turns: list[Turn] = []
    turn: Optional[Turn] = None
    pending: list[ToolBlock] = []
    allowed_roots = (_session_root(path),)
    latest_model = ""
    latest_effort = ""
    for index in order:
        step = steps.pop(index)
        ts = parse_timestamp(step.get("created_at"))
        if step.get("type") == "USER_INPUT" and (step.get("source") in prompts or "*" in prompts):
            changed_label = settings_model_change(step.get("content"))
            if changed_label:
                sel_model, sel_effort = antigravity_db.parse_model_selection("", changed_label)
                if sel_model:
                    latest_model = sel_model
                    latest_effort = sel_effort or ""
            images = _pictures(step.get("media"), allowed_roots=allowed_roots)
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
            step_model, step_effort = _model_selection(step, index, models, model_details)
            if step_model:
                turn.model = step_model
                latest_model = step_model
                if step_effort:
                    latest_effort = step_effort
                elif step_model.startswith("gemini-pro-orchestrator"):
                    latest_effort = ""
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
                tool = pending.pop(0)
                parts = [p for p in [_result(step.get("content"))] if p]
                for item in step.get("media") if isinstance(step.get("media"), list) else []:
                    if isinstance(item, dict):
                        parts.append(_media_label(item))
                error = step.get("error")
                if error:
                    tool.is_error = True
                    if not parts:
                        parts.append(str(error).strip())
                tool.result = "\n".join(parts)
            turn.ended_at = ts or turn.ended_at
    if selection_out is not None and (latest_model or latest_effort):
        selection_out.append((latest_model, latest_effort))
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


_MARKDOWN_ARTIFACT_EXTS = {".md", ".markdown", ".mdx"}
_HTML_ARTIFACT_EXTS = {".html", ".htm"}
_BINARY_ARTIFACT_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".pdf", ".zip", ".tar", ".gz", ".mp4", ".mov", ".webm", ".mp3", ".wav",
}


def _artifacts(folder: Path, turns: list[Turn]) -> None:
    """Each document Antigravity wrote for the person, as it reads now, after the last call
    that wrote it."""
    for meta in sorted(folder.glob("*.metadata.json")):
        path = meta.with_name(meta.name[: -len(".metadata.json")])
        suffix = path.suffix.lower()
        if suffix in _BINARY_ARTIFACT_EXTS:
            continue
        real_path = is_path_within(path, (folder,))
        if real_path is None:
            continue
        try:
            if not real_path.is_file() or real_path.stat().st_size > ARTIFACT_BYTES:
                continue
            text = real_path.read_text(encoding="utf-8", errors="replace").strip()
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
        if suffix in _MARKDOWN_ARTIFACT_EXTS:
            body = f"**{path.name}**\n\n{text}"
        else:
            longest = max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0)
            fence = "`" * max(3, longest + 1)
            lang = "visual" if suffix in _HTML_ARTIFACT_EXTS else re.sub(r"[^a-z0-9_+-]", "", suffix.lstrip("."))
            body = f"**{path.name}**\n\n{fence}{lang}\n{text}\n{fence}"
        turn.blocks.insert(k + 1, {"type": "text", "text": body})


def parse(conversation: Conversation) -> ExternalSession:
    session = ExternalSession(
        agent=ANTIGRAVITY,
        source_id=conversation.id,
        path=conversation.path,
        cwd=conversation.cwd,
        title=conversation.title,
        title_is_fallback=conversation.title_is_fallback,
    )
    if conversation.row_only:
        return session
    selection: list[tuple[str, str]] = []
    session.turns = _turns(
        conversation.path,
        model_details=antigravity_db.step_model_details(conversation.database),
        selection_out=selection,
    )
    _fold(session.turns, conversation.subagents)
    _artifacts(conversation.path.parents[2], session.turns)
    if selection:
        session.model, session.thinking_effort = selection[-1]
    if not session.model:
        session.model = next((t.model for t in reversed(session.turns) if t.model), "")
    if session.turns and (not session.title or session.title_is_fallback):
        session.title = fallback_title(session.turns[0].user_text) or session.title
        session.title_is_fallback = True
    return session


#: A background command or timer can stay silent in the transcript longer than a
#: foreground turn while it waits for completion.
BG_QUIET_SECONDS = 3600.0
_BG_TASK_ID = re.compile(r"Tool is running as a background task with task id:\s*([^\s]+)")
_BG_TASK_DESC = re.compile(r"^Task Description:\s*(.+)$", re.MULTILINE)
_TIMER_PARTS = re.compile(r"(\d+)\s*([hms])")
_SYS_FINISHED = re.compile(r'Task id "([^"]+)" finished')
_SYS_SENDER = re.compile(r"sender=([^\s]+)")
_SYS_DONE_MARKER = re.compile(
    r"finished with result:|Wait cancelled|cancelled|canceled|stopped|Timer fired|expired",
    re.IGNORECASE,
)


def _unquote(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, str):
                return parsed.strip()
        except (ValueError, TypeError):
            return text[1:-1].strip()
    return text


def is_background_handoff(step: dict[str, Any]) -> bool:
    """Whether a MODEL step handed off a tool call to a background command or timer.

    Antigravity writes these steps with ``status: "RUNNING"`` and never rewrites
    them to ``DONE``; completion arrives later as a ``SYSTEM_MESSAGE`` step.
    """
    if not _is_tool_result(step):
        return False
    content = step.get("content")
    return isinstance(content, str) and bool(_BG_TASK_ID.search(content))


def _parse_timer_seconds(args: dict[str, Any], description: str) -> Optional[int]:
    raw = args.get("DurationSeconds")
    if raw is not None:
        try:
            secs = int(float(_unquote(raw)))
            if secs > 0:
                return secs
        except (ValueError, TypeError):
            pass
    if description.startswith("Timer:"):
        head = description.split(",", 1)[0]
        total = 0
        for amount, unit in _TIMER_PARTS.findall(head):
            mult = 3600 if unit == "h" else 60 if unit == "m" else 1
            total += int(amount) * mult
        if total > 0:
            return total
    return None


def _format_timer_label(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return "Timer"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts: list[str] = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s or not parts:
        parts.append(f"{s}s")
    return f"{' '.join(parts)} timer"


def _bg_task_entry(
    task_id: str,
    call_name: str,
    call_args: dict[str, Any],
    description: str,
    started_at: Optional[float],
) -> dict[str, Any]:
    is_timer = call_name == "schedule" or description.startswith("Timer:")
    duration_s = _parse_timer_seconds(call_args, description) if is_timer else None
    if is_timer:
        label = _format_timer_label(duration_s)
        kind = "timer"
    else:
        kind = "command"
        summary = _unquote(call_args.get("toolSummary"))
        cmd = _unquote(call_args.get("CommandLine")).splitlines()[0] if call_args.get("CommandLine") else ""
        raw_label = summary or description or cmd or call_name or "command"
        label = raw_label if len(raw_label) <= 72 else raw_label[:71] + "…"
    entry: dict[str, Any] = {"id": task_id, "kind": kind, "label": label}
    if started_at is not None:
        entry["started_at"] = started_at
    if duration_s is not None:
        entry["duration_s"] = duration_s
        if started_at is not None:
            entry["ends_at"] = started_at + duration_s
    if is_timer and _unquote(call_args.get("TimerCondition")).lower() == "any":
        entry["_cancel_on_any"] = True
    return entry


def _apply_system_message(content: str, bg_tasks: dict[str, dict[str, Any]]) -> bool:
    """Update ``bg_tasks`` from a ``SYSTEM_MESSAGE`` step; return whether a wakeup occurred."""
    if "background tasks have been stopped due to server restart" in content:
        bg_tasks.clear()
        return False
    woke = False
    for match in _SYS_FINISHED.finditer(content):
        bg_tasks.pop(match.group(1), None)
        woke = True
    if _SYS_DONE_MARKER.search(content):
        for match in _SYS_SENDER.finditer(content):
            sender = match.group(1)
            if sender in bg_tasks:
                bg_tasks.pop(sender, None)
                woke = True
    if woke:
        for tid in [k for k, v in bg_tasks.items() if v.get("_cancel_on_any")]:
            bg_tasks.pop(tid, None)
    return woke


#: The most of a call's argument that is kept; what is shown of one is shorter.
_ARGUMENT_CHARACTERS = 2000


def _doing_step(step: dict[str, Any]) -> dict[str, Any]:
    """``step`` with only what ``_Tail.activity`` reads. A subagent is mostly one turn, so
    its whole transcript, each tool's output with it, would stay in memory."""
    kept = {key: step[key] for key in ("type", "source", "status", "created_at") if key in step}
    calls = step.get("tool_calls")
    if isinstance(calls, list):
        kept["tool_calls"] = [
            {"name": call.get("name"), "args": {
                key: _unquote(value)[:_ARGUMENT_CHARACTERS]
                if isinstance(value, str) and len(value) > _ARGUMENT_CHARACTERS else value
                for key, value in (call["args"].items() if isinstance(call.get("args"), dict) else ())
                if isinstance(value, (str, int, float))}}
            for call in calls if isinstance(call, dict)]
    content = step.get("content")
    if step.get("type") == "SYSTEM_MESSAGE":
        kept["content"] = content
    elif _is_tool_result(step) and (task := _BG_TASK_ID.search(str(content or ""))):
        shown = _BG_TASK_DESC.search(str(content))
        kept["content"] = "\n".join(found.group(0) for found in (task, shown) if found)
    return kept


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

    def activity(self, now: Optional[float] = None) -> Optional[Activity]:
        now = time.time() if now is None else now
        since: Optional[float] = None
        open_turn = False
        waiting: list[tuple[str, dict[str, Any]]] = []
        bg_tasks: dict[str, dict[str, Any]] = {}
        for index in self.order:
            step = self.steps[index]
            if step.get("type") == "USER_INPUT" and (step.get("source") in self.prompts or "*" in self.prompts):
                open_turn, waiting, bg_tasks = True, [], {}
                since = parse_timestamp(step.get("created_at"))
            elif step.get("source") == "SYSTEM" and step.get("type") == "SYSTEM_MESSAGE":
                content = str(step.get("content") or "")
                if _apply_system_message(content, bg_tasks):
                    open_turn = True
                    if since is None:
                        since = parse_timestamp(step.get("created_at"))
            elif step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE":
                calls = [c for c in step.get("tool_calls") or [] if isinstance(c, dict)]
                waiting = [(str(c.get("name") or "tool"), c.get("args") if isinstance(c.get("args"), dict) else {})
                           for c in calls]
                for cname, cargs in waiting:
                    if cname == "manage_task" and _unquote(cargs.get("Action")) == "kill":
                        bg_tasks.pop(_unquote(cargs.get("TaskId")), None)
                if waiting or step.get("status", "DONE") != "DONE":
                    open_turn = True
                    if since is None:
                        since = parse_timestamp(step.get("created_at"))
                else:
                    open_turn = False
            elif _is_tool_result(step):
                call_name, call_args = waiting.pop(0) if waiting else ("", {})
                content = str(step.get("content") or "")
                match = _BG_TASK_ID.search(content)
                if match:
                    desc_match = _BG_TASK_DESC.search(content)
                    desc = desc_match.group(1).strip() if desc_match else ""
                    started = parse_timestamp(step.get("created_at"))
                    tid = match.group(1)
                    bg_tasks[tid] = _bg_task_entry(tid, call_name, call_args, desc, started)
                elif step.get("status", "DONE") == "RUNNING":
                    open_turn = True
                    waiting.insert(0, (call_name, call_args))
                    if since is None:
                        since = parse_timestamp(step.get("created_at"))

        active_tasks = tuple(
            {k: v for k, v in task.items() if not k.startswith("_")}
            for task in bg_tasks.values()
            if not (task.get("kind") == "timer" and isinstance(task.get("ends_at"), (int, float))
                    and now > float(task["ends_at"]) + 30.0)
        )
        if not open_turn:
            if active_tasks:
                earliest = min((t["started_at"] for t in active_tasks if "started_at" in t), default=since)
                return Activity("waiting", None, earliest, tasks=active_tasks)
            return None
        if waiting:
            return Activity("tool", waiting[0][0], since, tasks=active_tasks)
        return Activity("thinking", None, since, tasks=active_tasks)


class LiveTranscripts:
    """The transcripts followed, each read only as it grows."""

    def __init__(self) -> None:
        self._tails: FollowedFiles[_Tail] = FollowedFiles()
        self._lock = threading.Lock()

    def activity(self, path: Path, prompts: tuple[str, ...] = ("USER_EXPLICIT",)) -> Optional[Activity]:
        key = str(path)
        with self._lock:
            tail = self._tails.take(key) or _Tail(prompts)
            if not path.exists():
                return None  # ``read_new`` answers the same for a file that did not change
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
                    tail.steps[index] = _doing_step(steps[index])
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
            self._tails.keep(key, tail)
        now = time.time()
        doing = tail.activity(now=now)
        if doing is None:
            return None
        quiet_limit = BG_QUIET_SECONDS if doing.tasks else QUIET_SECONDS
        if now - tail.written > quiet_limit:
            return None
        return doing


#: The transcripts this process follows.
transcripts = LiveTranscripts()


def activity(conversation: Conversation) -> Optional[Activity]:
    """What the conversation is doing now: its own turn, else a subagent it started that
    still runs (shown as the subagent at work)."""
    if conversation.row_only:
        return None
    own = transcripts.activity(conversation.path)
    if own is not None:
        return own
    for sub in reversed(conversation.subagents):
        doing = transcripts.activity(sub.path, prompts=("*",))
        if doing is not None:
            return Activity("tool", sub.agent_name or "invoke_subagent", doing.since)
    return None
