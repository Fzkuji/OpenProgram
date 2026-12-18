"""Fill a temporary home with a large synthetic user, for testing how the worker answers under load.

A worker started on a fresh profile has nothing to do in the background, so
it answers at once whatever its code does. A person who has used OpenProgram
and other agents for months gives it a great deal: their conversations to
list and count tokens of, their Programs to scan, and the other apps'
conversations to bring in (Antigravity, Claude Code, Codex) and to count the
usage of. This module writes such a user into a temporary home, all of it
made up and derived from a seed, so a worker started with

    HOME=<home> OPENPROGRAM_PROFILE=<profile>

(``worker_environment`` gives the whole environment) does that work while a
test measures how fast it answers. It writes:

* OpenProgram's own conversations, through the session store in a child
  process that has the temporary home: many across several projects, a few
  with hundreds of turns, replies with tool calls and results of a few KB,
  some of them in Chinese;
* Programs: user packages in ``<state>/programs/`` with agentic entries
  (``Agent`` roles) that import each other, as the Programs page analyses;
* Antigravity's data, ``~/.gemini/antigravity`` (the app) and
  ``~/.gemini/antigravity-cli`` (``agy``): each conversation's transcript,
  its SQLite database with protobuf step and generator rows, and the
  ``conversation_summaries.db`` that names them, with subagents, artifacts
  and conversations known only from their row;
* Claude Code's transcripts, ``~/.claude/projects/<folder>/<id>.jsonl``,
  started in a terminal (``entrypoint`` ``cli``), with token usage and some
  subagent files;
* Codex's rollouts, ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``, its
  ``state_5.sqlite`` thread list and ``session_index.jsonl``, with token
  counts.

The other apps' files are written as those apps write them, in the formats
``state/store/session/external_import`` and ``models/usage/harnesses``
read. Nothing outside the given home is read or written, and nothing reaches
the network. Only standard library calls are used for the files (no links,
no shell tools), so it runs the same on Windows.

    .venv/bin/python -m scripts.testing.worker_responsiveness_seed <home> --profile load --scale small

``small`` takes a few seconds (for a unit test). ``large`` (3,000 conversations
of OpenProgram's own, about 1,100 of the other apps', some 450 MB) takes about
three minutes, most of it the session store writing OpenProgram's own.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import subprocess
import sys
import time
import uuid

REPOSITORY = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Scale:
    """How much of each kind is written."""

    name: str
    #: OpenProgram's own conversations, the projects they are in, and the turns of each.
    own_conversations: int
    own_projects: int
    own_turns: tuple[int, int]
    own_long: int
    own_long_turns: int
    #: Programs: user packages and the modules in each.
    program_packages: int
    program_modules: int
    #: Antigravity's app and ``agy``: conversations, and the long ones' turns.
    antigravity: int
    antigravity_cli: int
    antigravity_turns: tuple[int, int]
    antigravity_long: int
    antigravity_long_turns: int
    #: Claude Code sessions.
    claude: int
    claude_turns: tuple[int, int]
    claude_long: int
    claude_long_turns: int
    #: Codex threads.
    codex: int
    codex_turns: tuple[int, int]
    codex_long: int
    codex_long_turns: int
    #: How far back the conversations go, in days (the usage index keeps 92).
    span_days: int = 60


SCALES = {
    "small": Scale(
        "small", own_conversations=30, own_projects=3, own_turns=(1, 6), own_long=1, own_long_turns=60,
        program_packages=4, program_modules=6,
        antigravity=10, antigravity_cli=4, antigravity_turns=(1, 4), antigravity_long=1, antigravity_long_turns=40,
        claude=12, claude_turns=(1, 5), claude_long=1, claude_long_turns=40,
        codex=12, codex_turns=(1, 5), codex_long=1, codex_long_turns=40,
    ),
    "large": Scale(
        "large", own_conversations=3000, own_projects=8, own_turns=(1, 6), own_long=16, own_long_turns=300,
        program_packages=30, program_modules=12,
        antigravity=260, antigravity_cli=60, antigravity_turns=(1, 10), antigravity_long=6,
        antigravity_long_turns=300,
        claude=400, claude_turns=(1, 12), claude_long=8, claude_long_turns=300,
        codex=400, codex_turns=(1, 12), codex_long=8, codex_long_turns=300,
    ),
}

#: Environment variables that send an app's or OpenProgram's files elsewhere than the home.
_REDIRECTS = (
    "OPENPROGRAM_DATA_DIR", "CLAUDE_CONFIG_DIR", "CLAUDE_APP_DIR", "CODEX_HOME", "ANTIGRAVITY_HOME",
    "T3CODE_HOME", "CURSOR_CONFIG_DIR", "HERMES_HOME", "DSH_HOME",
)


def state_dir(home: Path, profile: str) -> Path:
    """The profile's state folder in ``home`` (``state/paths.py``)."""
    return Path(home) / f".openprogram-{profile}"


def worker_environment(home: Path, profile: str, base: dict | None = None) -> dict[str, str]:
    """The environment a worker (or any process) uses to see ``home`` as the person's.

    ``HOME`` and, for Windows, ``USERPROFILE`` and the app-data folders point
    into it; the variables that would send an app's files elsewhere are left
    out."""
    home = Path(home).resolve()
    environment = {key: value for key, value in (os.environ if base is None else base).items()
                   if key not in _REDIRECTS}
    environment.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home / "AppData" / "Local"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "OPENPROGRAM_PROFILE": profile,
    })
    if os.name == "nt":
        environment["HOMEDRIVE"], environment["HOMEPATH"] = os.path.splitdrive(str(home))
    return environment


# -- made-up text ----------------------------------------------------------------

_WORDS = (
    "worker session index cache branch commit render stream token budget context window reply "
    "model request handler listener socket frame queue backlog latency throughput thread lock "
    "snapshot ledger import transcript rollout database protobuf varint schema migration column "
    "project folder program module package entry agent planner reviewer outline draft summary "
    "compaction prompt answer question test fixture assertion coverage benchmark profile flame "
    "graph trace span metric counter histogram percentile timeout retry backoff jitter health "
    "check endpoint route payload header cookie session lease heartbeat watcher notice debounce "
    "settle poll reconcile pass sidebar panel tab list row virtual scroll page layout style theme "
    "parser lexer tokenizer encoder decoder buffer chunk offset length size bytes file path line"
).split()
_CJK = (
    "这个改动让侧栏在列表很长时也保持流畅。",
    "我们先看一下后台扫描占用了多少时间，再决定要不要把它挪到子进程里。",
    "测试在四倍降速下跑了三遍，结果基本一致，误差在几毫秒以内。",
    "请把导入的对话按项目分组，并保留原来的标题。",
    "这里的锁只保护索引本身，不要在持有它的时候读磁盘。",
    "长对话第一次打开时只读最近的十轮，其余的等滚动到再读。",
    "如果数据库被别的进程占着，就等下一轮再读，不要阻塞请求。",
    "令牌统计用的是提供方报告的用量，没有的时候才按字符估算。",
    "这个函数会在每个会话上调用一次，所以要注意它的开销。",
    "日志里显示同步花了十二秒，期间界面没有响应。",
)
_COMMANDS = (
    "git status --short", "python -m pytest tests/component -q", "ls -la src", "rg --files | head -200",
    "npm run build", "python -m scripts.check --fast", "git log --oneline -20", "du -sh build",
)


def _uuid(rng: random.Random) -> str:
    """A version 4 uuid drawn from ``rng`` (Claude Code compares only those)."""
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


class Text:
    """Made-up prose, code and tool output, drawn from a seeded generator.

    Lines are made once into a pool and put together from it, so megabytes
    of text cost little to make."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.sentences = [self._sentence() for _ in range(400)]
        self.code = [self._code_line(i) for i in range(400)]
        self.listing = [self._listing_line() for _ in range(400)]

    def _sentence(self) -> str:
        words = [self.rng.choice(_WORDS) for _ in range(self.rng.randint(6, 18))]
        return " ".join(words).capitalize() + "."

    def _code_line(self, index: int) -> str:
        rng = self.rng
        name, other = rng.choice(_WORDS), rng.choice(_WORDS)
        shapes = (
            f"def {name}_{index}({other}: int) -> int:",
            f"    return {other} * {rng.randint(2, 99)} + len({name}_{rng.randint(0, 9)})",
            f"    if not {name}:",
            f"        raise ValueError(\"{name} {other} missing\")",
            f"{name.upper()}_{index} = {rng.randint(0, 10_000)}",
            f"    for item in {name}s:",
            f"        {other}.append(item.{rng.choice(_WORDS)})",
            f"from .{name} import {other}_{index}",
        )
        return rng.choice(shapes)

    def _listing_line(self) -> str:
        rng = self.rng
        return (f"-rw-r--r--  1 user  staff  {rng.randint(100, 90_000):>6}  "
                f"src/{rng.choice(_WORDS)}/{rng.choice(_WORDS)}_{rng.randint(0, 999)}.py")

    def sentence(self) -> str:
        return self.rng.choice(self.sentences)

    def prompt(self, cjk: bool) -> str:
        if cjk:
            return "".join(self.rng.choice(_CJK) for _ in range(self.rng.randint(1, 3)))
        return " ".join(self.sentence() for _ in range(self.rng.randint(1, 3)))

    def reply(self, cjk: bool) -> str:
        parts = []
        for _ in range(self.rng.randint(1, 4)):
            if cjk and self.rng.random() < 0.6:
                parts.append("".join(self.rng.choice(_CJK) for _ in range(self.rng.randint(2, 5))))
            else:
                parts.append(" ".join(self.sentence() for _ in range(self.rng.randint(2, 6))))
        if self.rng.random() < 0.3:
            parts.append("```python\n" + "\n".join(self.rng.choice(self.code) for _ in range(8)) + "\n```")
        return "\n\n".join(parts)

    def thinking(self) -> str:
        return " ".join(self.sentence() for _ in range(self.rng.randint(1, 4)))

    def output(self, low: int = 600, high: int = 5000) -> str:
        """A tool's result of ``low`` to ``high`` characters: a listing or a file."""
        pool = self.code if self.rng.random() < 0.5 else self.listing
        size = self.rng.randint(low, high)
        lines, length = [], 0
        while length < size:
            line = self.rng.choice(pool)
            lines.append(line)
            length += len(line) + 1
        return "\n".join(lines)

    def call(self, folder: str) -> tuple[str, dict]:
        """A tool call: (kind, arguments) with ``kind`` one of read, bash, grep, write."""
        kind = self.rng.choice(("read", "read", "bash", "grep", "write"))
        name = f"{self.rng.choice(_WORDS)}_{self.rng.randint(0, 999)}.py"
        if kind == "read":
            return kind, {"path": f"{folder}/src/{name}"}
        if kind == "bash":
            return kind, {"command": self.rng.choice(_COMMANDS)}
        if kind == "grep":
            return kind, {"pattern": self.rng.choice(_WORDS), "path": f"{folder}/src"}
        return kind, {"path": f"{folder}/src/{name}", "content": self.output(200, 1200)}


def _iso(at: float) -> str:
    """``at`` as the ISO time the apps write, with milliseconds and a ``Z``."""
    moment = datetime.fromtimestamp(at, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _turns(rng: random.Random, index: int, scale_long: int, long_turns: int, span: tuple[int, int]) -> int:
    """How many turns conversation ``index`` has: the first ``scale_long`` are long."""
    if index < scale_long:
        return long_turns + rng.randint(0, long_turns // 4)
    return rng.randint(*span)


def _start(rng: random.Random, now: float, span_days: int, turns: int) -> float:
    """When a conversation of ``turns`` turns began, leaving room for them before ``now``."""
    room = turns * 1500 + 3600
    return now - room - rng.uniform(0, span_days * 86400 - room)


def _write_lines(path: Path, records, at: float | None = None) -> tuple[int, int]:
    """Write ``records`` as JSON lines; (lines, bytes). ``at`` becomes the file's time."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = 0
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            lines += 1
    if at is not None:
        os.utime(path, (at, at))
    return lines, path.stat().st_size


def _folders(home: Path, count: int) -> list[Path]:
    """The person's project folders, ``~/work/<name>``, made."""
    names = ("atlas", "harbor", "lumen", "quarry", "meridian", "cobalt", "tundra", "saffron",
             "orbit", "willow", "ember", "glacier")
    folders = []
    for index in range(count):
        folder = home / "work" / (names[index % len(names)] + ("" if index < len(names) else f"-{index}"))
        (folder / "src").mkdir(parents=True, exist_ok=True)
        (folder / "README.md").write_text(f"# {folder.name}\n\nA synthetic project.\n", encoding="utf-8")
        folders.append(folder)
    return folders


def _folder_for(rng: random.Random, folders: list[Path], home: Path) -> Path:
    """A conversation's folder: mostly a project's, sometimes one that is gone."""
    if rng.random() < 0.15:
        return home / "work" / "gone" / f"old-{rng.randint(0, 99)}"
    return rng.choice(folders)


def _size(root: Path) -> int:
    total = 0
    for directory, _names, files in os.walk(root):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(directory, name))
            except OSError:
                pass
    return total


# -- Antigravity ---------------------------------------------------------------

def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_int(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _pb_bytes(number: int, data: bytes | str) -> bytes:
    data = data.encode("utf-8") if isinstance(data, str) else data
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _step_metadata(at: float, generator: int, usage: tuple[int, int, int, int, str] | None) -> bytes:
    """A step's ``CortexStepMetadata`` (``antigravity_db``): 1 its time, 9 the call's
    usage on a model's step, 20.3 its generator (left out for generator 0)."""
    seconds = int(at)
    message = _pb_bytes(1, _pb_int(1, seconds) + _pb_int(2, int((at - seconds) * 1e9)))
    if usage is not None:
        given, output, written, read, response = usage
        message += _pb_bytes(9, _pb_int(2, given) + _pb_int(3, output) + _pb_int(4, written)
                             + _pb_int(5, read) + _pb_bytes(11, response))
    if generator:
        message += _pb_bytes(20, _pb_int(3, generator))
    return message


def _generator_data(model: str, step: int) -> bytes:
    """A generator's row: field 1 the message asked of the model, its 19 the model and
    its 20 ``last_step_index`` (the step it answered, less one)."""
    entry = _pb_bytes(1, "last_step_index") + _pb_bytes(2, str(step - 1))
    return _pb_bytes(1, _pb_bytes(19, model) + _pb_bytes(20, entry))


_AG_MODELS = ("gemini-4-argon", "gemini-3.8-flash-n", "gemini-pro-orchestrator-argon", "claude-sonnet-4-5")
_AG_TOOLS = {"read": "view_file", "bash": "run_command", "grep": "grep_search", "write": "write_to_file"}


def _ag_arguments(kind: str, arguments: dict, folder: str) -> dict:
    if kind == "read":
        return {"AbsolutePath": arguments["path"]}
    if kind == "bash":
        return {"CommandLine": arguments["command"], "Cwd": folder}
    if kind == "grep":
        return {"Query": arguments["pattern"], "SearchPath": arguments["path"]}
    return {"TargetFile": arguments["path"], "CodeContent": arguments["content"]}


class _Antigravity:
    """One data folder's conversations: transcripts, databases and their summary rows."""

    def __init__(self, data: Path, text: Text, rng: random.Random) -> None:
        self.data, self.text, self.rng = data, text, rng
        self.rows: list[tuple] = []
        self.archived: list[str] = []
        self.stats = {"conversations": 0, "subagents": 0, "row_only": 0, "steps": 0}

    def conversation(self, cid: str, folder: Path, turns: int, start: float, cjk: bool, *,
                     parent: str = "", agent: str = "", subagents: tuple[str, ...] = (),
                     artifact: bool = False, prompt_source: str = "USER_EXPLICIT") -> float:
        """Write one conversation; the time of its last step."""
        rng, text = self.rng, self.text
        steps: list[dict] = []
        rows: list[tuple[int, bytes]] = []
        generators: list[tuple[int, bytes]] = []
        at = start
        brain = self.data / "brain" / cid
        waiting = list(subagents)
        model = rng.choice(_AG_MODELS)
        title = ""
        for turn in range(turns):
            prompt = text.prompt(cjk)
            title = title or prompt[:60]
            note = f"<ADDITIONAL_METADATA>\nThe current local time is: {_iso(at)}.\n</ADDITIONAL_METADATA>"
            steps.append({"step_index": len(steps), "source": prompt_source, "type": "USER_INPUT",
                          "status": "DONE", "created_at": _iso(at),
                          "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n{note}"})
            rows.append((len(steps) - 1, _step_metadata(at, 0, None)))
            for round_ in range(rng.randint(0, 4) + 1):
                at += rng.uniform(2, 40)
                final = round_ > 0 and rng.random() < 0.35
                calls = []
                if not final:
                    for _ in range(rng.randint(1, 3)):
                        kind, arguments = text.call(str(folder))
                        calls.append((kind, _ag_arguments(kind, arguments, str(folder))))
                    if waiting and turn == 0 and round_ == 0:
                        calls.append(("subagent", {"Task": text.sentence()}))
                if artifact and turn == turns - 1 and round_ == 0:
                    calls.append(("write", {"TargetFile": str(brain / "implementation_plan.md"),
                                            "CodeContent": "# Plan"}))
                generator = len(generators)
                step = len(steps)
                given, output = rng.randint(800, 40_000), rng.randint(40, 3000)
                read, written = rng.randint(0, 60_000), rng.randint(0, 4000)
                planner = {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                           "created_at": _iso(at), "model": "MODEL_PLACEHOLDER_M26",
                           "input_tokens": given, "cache_read_tokens": read, "output_tokens": output}
                if rng.random() < 0.6:
                    planner["thinking"] = text.thinking()
                if final or rng.random() < 0.5:
                    planner["content"] = text.reply(cjk)
                if calls:
                    planner["tool_calls"] = [{"name": _AG_TOOLS.get(kind, "invoke_subagent"), "args": args}
                                             for kind, args in calls]
                steps.append(planner)
                response = f"resp_{_uuid(rng)}"
                rows.append((step, _step_metadata(at, generator, (given, output, written, read, response))))
                generators.append((generator, _generator_data(model, step)))
                for kind, args in calls:
                    at += rng.uniform(0.5, 8)
                    if kind == "subagent":
                        sub = waiting.pop(0)
                        result = f"Subagent {sub} started."
                    else:
                        result = text.output()
                    steps.append({"step_index": len(steps), "source": "MODEL", "type": "GENERIC", "status": "DONE",
                                  "created_at": _iso(at),
                                  "content": f"Created At: {_iso(at)}\nCompleted At: {_iso(at)}\n{result}"})
                    rows.append((len(steps) - 1, _step_metadata(at, generator, None)))
                if final:
                    break
            at += rng.uniform(60, 600)
        path = brain / ".system_generated" / "logs" / "transcript_full.jsonl"
        _write_lines(path, steps, at)
        if artifact:
            plan = brain / "implementation_plan.md"
            plan.write_text("# Plan\n\n" + text.reply(cjk) + "\n", encoding="utf-8")
            meta = brain / "implementation_plan.md.metadata.json"
            meta.write_text(json.dumps({"artifactType": "ARTIFACT_TYPE_IMPLEMENTATION_PLAN", "summary": title}),
                            encoding="utf-8")
            for written in (plan, meta):
                os.utime(written, (at, at))
        self.database(cid, rows, generators, at)
        self.rows.append((cid, title, title, _iso(at), json.dumps([folder.as_uri()]), parent or None, agent or None))
        self.stats["subagents" if parent else "conversations"] += 1
        self.stats["steps"] += len(steps)
        return at

    def row_only(self, cid: str, folder: Path, start: float) -> None:
        """A conversation from before transcripts: its row and its database, no transcript."""
        rows = [(0, _step_metadata(start, 0, None)),
                (1, _step_metadata(start + 5, 0, (1200, 300, 0, 0, f"resp_{_uuid(self.rng)}")))]
        self.database(cid, rows, [(0, _generator_data(self.rng.choice(_AG_MODELS), 1))], start + 5)
        title = self.text.sentence()[:60]
        self.rows.append((cid, title, title, _iso(start + 5), json.dumps([folder.as_uri()]), None, None))
        self.stats["row_only"] += 1

    def database(self, cid: str, rows: list[tuple[int, bytes]], generators: list[tuple[int, bytes]],
                 at: float) -> None:
        path = self.data / "conversations" / f"{cid}.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                "CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer NOT NULL DEFAULT 0, metadata blob);"
                "CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob, size integer NOT NULL DEFAULT 0);")
            connection.executemany("INSERT INTO steps (idx, step_type, metadata) VALUES (?, 15, ?)", rows)
            connection.executemany("INSERT INTO gen_metadata (idx, data, size) VALUES (?, ?, ?)",
                                   [(i, data, len(data)) for i, data in generators])
            connection.commit()
        finally:
            connection.close()
        os.utime(path, (at, at))

    def summaries(self) -> None:
        connection = sqlite3.connect(self.data / "conversation_summaries.db")
        try:
            connection.executescript(
                "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text, preview text,"
                " last_modified_time datetime, workspace_uris text, parent_conversation_id text, agent_name text);"
                "CREATE TABLE conversations_fts (conversation_id text, archived integer NOT NULL DEFAULT 0);")
            connection.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)", self.rows)
            connection.executemany("INSERT INTO conversations_fts VALUES (?, ?)",
                                   [(row[0], int(row[0] in self.archived)) for row in self.rows])
            connection.commit()
        finally:
            connection.close()


def _seed_antigravity(home: Path, scale: Scale, seed: int, now: float, folders: list[Path]) -> dict:
    rng = random.Random(f"{seed}:antigravity")
    text = Text(rng)
    totals = {"conversations": 0, "subagents": 0, "row_only": 0, "steps": 0, "archived": 0}
    for data, count, long_count in ((home / ".gemini" / "antigravity", scale.antigravity, scale.antigravity_long),
                                    (home / ".gemini" / "antigravity-cli", scale.antigravity_cli, 0)):
        writer = _Antigravity(data, text, rng)
        for index in range(count):
            cid = _uuid(rng)
            folder = _folder_for(rng, folders, home)
            if index >= long_count and index % 25 == 7:
                writer.row_only(cid, folder, _start(rng, now, scale.span_days, 1))
                continue
            turns = _turns(rng, index, long_count, scale.antigravity_long_turns, scale.antigravity_turns)
            start = _start(rng, now, scale.span_days, turns)
            subagents = tuple(_uuid(rng) for _ in range(1 if index % 9 == 3 else 0))
            cjk = rng.random() < 0.2
            ended = writer.conversation(cid, folder, turns, start, cjk, subagents=subagents,
                                        artifact=index % 7 == 2)
            for sub in subagents:
                writer.conversation(sub, folder, 1, start + 30, cjk, parent=cid, agent="Browser Agent",
                                    prompt_source="SUBAGENT")
                ended = max(ended, start + 30)
            if index % 40 == 9:
                writer.archived.append(cid)
        writer.summaries()
        for key, value in writer.stats.items():
            totals[key] += value
        totals["archived"] += len(writer.archived)
    totals["cli_conversations"] = scale.antigravity_cli
    totals["bytes"] = _size(home / ".gemini")
    return totals


# -- Claude Code ---------------------------------------------------------------

_CLAUDE_MODELS = ("claude-sonnet-4-5-20250929", "claude-opus-4-1-20250805", "claude-haiku-4-5-20251001")
_CLAUDE_TOOLS = {"read": "Read", "bash": "Bash", "grep": "Grep", "write": "Write"}


def _claude_arguments(kind: str, arguments: dict) -> dict:
    if kind == "read":
        return {"file_path": arguments["path"]}
    if kind == "bash":
        return {"command": arguments["command"], "description": "Run a check"}
    if kind == "grep":
        return {"pattern": arguments["pattern"], "path": arguments["path"]}
    return {"file_path": arguments["path"], "content": arguments["content"]}


def _claude_session(rng: random.Random, text: Text, sid: str, folder: Path, turns: int, start: float,
                    cjk: bool, *, sidechain: bool = False) -> tuple[list[dict], float]:
    """One Claude Code transcript's records, as the CLI writes them; the time of its last."""
    records: list[dict] = []
    parent = None
    at = start
    model = rng.choice(_CLAUDE_MODELS)
    base = {"isSidechain": sidechain, "userType": "external", "cwd": str(folder), "sessionId": sid,
            "version": "2.1.14", "gitBranch": "main", "entrypoint": "cli"}

    def add(record: dict) -> None:
        nonlocal parent
        record = {"parentUuid": parent, **base, **record, "uuid": _uuid(rng), "timestamp": _iso(at)}
        records.append(record)
        parent = record["uuid"]

    for turn in range(turns):
        add({"type": "user", "message": {"role": "user", "content": text.prompt(cjk)}})
        for round_ in range(rng.randint(1, 4)):
            at += rng.uniform(2, 30)
            message_id, request = f"msg_{_uuid(rng).replace('-', '')[:24]}", f"req_{_uuid(rng).replace('-', '')[:24]}"
            usage = {"input_tokens": rng.randint(3, 40), "cache_creation_input_tokens": rng.randint(0, 6000),
                     "cache_read_input_tokens": rng.randint(0, 80_000), "output_tokens": rng.randint(20, 2500),
                     "service_tier": "standard"}
            usage["cache_creation"] = {"ephemeral_5m_input_tokens": usage["cache_creation_input_tokens"],
                                       "ephemeral_1h_input_tokens": 0}
            blocks: list[dict] = []
            if rng.random() < 0.5:
                blocks.append({"type": "thinking", "thinking": text.thinking(), "signature": "c2lnbmF0dXJl"})
            last = round_ > 0 and rng.random() < 0.4
            if last or rng.random() < 0.5:
                blocks.append({"type": "text", "text": text.reply(cjk)})
            calls = []
            if not last:
                for _ in range(rng.randint(1, 2)):
                    kind, arguments = text.call(str(folder))
                    call_id = f"toolu_{_uuid(rng).replace('-', '')[:24]}"
                    blocks.append({"type": "tool_use", "id": call_id, "name": _CLAUDE_TOOLS[kind],
                                   "input": _claude_arguments(kind, arguments)})
                    calls.append(call_id)
            for block in blocks:
                # One record a content block, each with the call's usage (as Claude Code writes them).
                add({"type": "assistant", "requestId": request, "message": {
                    "id": message_id, "type": "message", "role": "assistant", "model": model,
                    "content": [block], "stop_reason": "tool_use" if calls else "end_turn",
                    "stop_sequence": None, "usage": usage}})
            for call_id in calls:
                at += rng.uniform(0.2, 6)
                result = text.output()
                add({"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": result, "is_error": False}]},
                    "toolUseResult": {"stdout": result[:200], "stderr": "", "interrupted": False}})
            if last:
                break
        if turn == 0 and not sidechain:
            records.append({"type": "ai-title", "aiTitle": text.sentence()[:50], "sessionId": sid})
        at += rng.uniform(60, 900)
    return records, at


def _seed_claude(home: Path, scale: Scale, seed: int, now: float, folders: list[Path]) -> dict:
    rng = random.Random(f"{seed}:claude")
    text = Text(rng)
    projects = home / ".claude" / "projects"
    totals = {"sessions": 0, "subagent_files": 0, "records": 0}
    for index in range(scale.claude):
        sid = _uuid(rng)
        folder = _folder_for(rng, folders, home)
        turns = _turns(rng, index, scale.claude_long, scale.claude_long_turns, scale.claude_turns)
        start = _start(rng, now, scale.span_days, turns)
        records, ended = _claude_session(rng, text, sid, folder, turns, start, rng.random() < 0.2)
        if index % 11 == 5:
            records.append({"type": "custom-title", "customTitle": f"Synthetic session {index}", "sessionId": sid})
        encoded = re.sub(r"[^A-Za-z0-9]", "-", str(folder))
        lines, _ = _write_lines(projects / encoded / f"{sid}.jsonl", records, ended)
        totals["sessions"] += 1
        totals["records"] += lines
        if index % 8 == 1:
            sub_records, _ = _claude_session(rng, text, sid, folder, 2, start + 20, False, sidechain=True)
            agent = f"agent-{_uuid(rng).replace('-', '')[:16]}"
            lines, _ = _write_lines(projects / encoded / sid / "subagents" / f"{agent}.jsonl", sub_records,
                                    start + 60)
            totals["subagent_files"] += 1
            totals["records"] += lines
    totals["bytes"] = _size(home / ".claude")
    return totals


# -- Codex -----------------------------------------------------------------------

_CODEX_MODELS = ("gpt-5-codex", "gpt-5", "gpt-5.1-codex-max")
_CODEX_COLUMNS = ("id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, name TEXT, model TEXT,"
                  " model_provider TEXT, updated_at INTEGER, updated_at_ms INTEGER, source TEXT,"
                  " originator TEXT, archived INTEGER, has_user_event INTEGER")


def _codex_rollout(rng: random.Random, text: Text, tid: str, folder: Path, turns: int, start: float, cjk: bool,
                   source: str, originator: str, model: str) -> tuple[list[dict], float]:
    at = start
    records: list[dict] = [{"timestamp": _iso(at), "type": "session_meta", "payload": {
        "id": tid, "timestamp": _iso(at), "cwd": str(folder), "originator": originator, "cli_version": "0.63.0",
        "instructions": None, "source": source, "model_provider": "openai", "git": {"branch": "main"}}}]
    total = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0,
             "total_tokens": 0}
    for turn in range(turns):
        turn_id = _uuid(rng)
        records.append({"timestamp": _iso(at), "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": turn_id, "model_context_window": 272000}})
        records.append({"timestamp": _iso(at), "type": "turn_context", "payload": {
            "turn_id": turn_id, "cwd": str(folder), "approval_policy": "on-request", "model": model,
            "effort": "medium", "summary": "auto", "sandbox_policy": {"type": "workspace-write"}}})
        content = [{"type": "input_text", "text": text.prompt(cjk)}]
        if turn == 0:
            content.insert(0, {"type": "input_text", "text": f"<environment_context>\n  <cwd>{folder}</cwd>\n"
                                                              "  <shell>zsh</shell>\n</environment_context>"})
        records.append({"timestamp": _iso(at), "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": content}})
        for round_ in range(rng.randint(1, 4)):
            at += rng.uniform(2, 30)
            records.append({"timestamp": _iso(at), "type": "response_item", "payload": {
                "type": "reasoning", "summary": [{"type": "summary_text", "text": text.thinking()}],
                "content": None, "encrypted_content": "gAAAAA" + "x" * rng.randint(40, 400)}})
            last = round_ > 0 and rng.random() < 0.4
            if not last:
                for _ in range(rng.randint(1, 2)):
                    kind, arguments = text.call(str(folder))
                    call_id = f"call_{_uuid(rng).replace('-', '')[:24]}"
                    command = arguments.get("command") or f"sed -n '1,200p' {arguments.get('path', '.')}"
                    records.append({"timestamp": _iso(at), "type": "response_item", "payload": {
                        "type": "function_call", "name": "shell", "call_id": call_id,
                        "arguments": json.dumps({"command": ["bash", "-lc", command], "workdir": str(folder)})}})
                    at += rng.uniform(0.2, 6)
                    records.append({"timestamp": _iso(at), "type": "response_item", "payload": {
                        "type": "function_call_output", "call_id": call_id,
                        "output": json.dumps({"output": text.output(), "metadata": {"exit_code": 0,
                                                                                    "duration_seconds": 0.4}})}})
            if last or rng.random() < 0.5:
                records.append({"timestamp": _iso(at), "type": "response_item", "payload": {
                    "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": text.reply(cjk)}]}})
            last_usage = {"input_tokens": rng.randint(2000, 90_000), "cached_input_tokens": 0,
                          "output_tokens": rng.randint(50, 3000), "reasoning_output_tokens": rng.randint(0, 1500)}
            last_usage["cached_input_tokens"] = rng.randint(0, last_usage["input_tokens"])
            last_usage["total_tokens"] = last_usage["input_tokens"] + last_usage["output_tokens"]
            for key in total:
                total[key] += last_usage[key]
            records.append({"timestamp": _iso(at), "type": "event_msg", "payload": {
                "type": "token_count",
                "info": {"total_token_usage": dict(total), "last_token_usage": last_usage,
                         "model_context_window": 272000},
                "rate_limits": {"limit_id": "codex",
                                "primary": {"used_percent": round(rng.uniform(0, 90), 1), "window_minutes": 300,
                                            "resets_at": int(at) + 3600},
                                "secondary": {"used_percent": round(rng.uniform(0, 60), 1),
                                              "window_minutes": 10080, "resets_at": int(at) + 86400}}}})
            if last:
                break
        records.append({"timestamp": _iso(at), "type": "event_msg",
                        "payload": {"type": "task_complete", "turn_id": turn_id}})
        at += rng.uniform(60, 900)
    return records, at


def _seed_codex(home: Path, scale: Scale, seed: int, now: float, folders: list[Path]) -> dict:
    rng = random.Random(f"{seed}:codex")
    text = Text(rng)
    codex = home / ".codex"
    codex.mkdir(parents=True, exist_ok=True)
    rows, names = [], []
    totals = {"threads": 0, "listed": 0, "records": 0}
    for index in range(scale.codex):
        tid = _uuid(rng)
        folder = _folder_for(rng, folders, home)
        turns = _turns(rng, index, scale.codex_long, scale.codex_long_turns, scale.codex_turns)
        start = _start(rng, now, scale.span_days, turns)
        # Most are the app's or the terminal's; a few are ``exec`` runs, which are not conversations.
        source, originator = (("exec", "codex_exec") if index % 13 == 6 else
                              ("vscode", "Codex Desktop") if index % 2 else ("cli", "codex_cli_rs"))
        model = rng.choice(_CODEX_MODELS)
        records, ended = _codex_rollout(rng, text, tid, folder, turns, start, rng.random() < 0.2, source,
                                        originator, model)
        day = datetime.fromtimestamp(start, tz=timezone.utc)
        path = (codex / "sessions" / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
                / f"rollout-{day:%Y-%m-%dT%H-%M-%S}-{tid}.jsonl")
        lines, _ = _write_lines(path, records, ended)
        archived = int(index % 50 == 10)
        title = text.sentence()[:60]
        rows.append((tid, str(path), str(folder), title, None, model, "openai", int(ended), int(ended * 1000),
                     source, originator, archived, 1))
        if index % 6 == 0:
            names.append({"id": tid, "thread_name": f"Synthetic thread {index}", "updated_at": _iso(ended)})
        totals["threads"] += 1
        totals["listed"] += int(source != "exec" and not archived)
        totals["records"] += lines
    connection = sqlite3.connect(codex / "state_5.sqlite")
    try:
        connection.execute(f"CREATE TABLE threads ({_CODEX_COLUMNS})")
        connection.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        connection.commit()
    finally:
        connection.close()
    _write_lines(codex / "session_index.jsonl", names)
    totals["bytes"] = _size(codex)
    return totals


# -- Programs ----------------------------------------------------------------------

_PROGRAM_TOPICS = ("survey", "triage", "digest", "audit", "ledger", "planner", "review", "harvest",
                   "compose", "index", "scout", "relay")


def _seed_programs(home: Path, profile: str, scale: Scale, seed: int) -> dict:
    """User packages in ``<state>/programs``: each a workflow with ``Agent`` roles whose entry
    calls the next package's, and helper modules that import one another."""
    rng = random.Random(f"{seed}:programs")
    text = Text(rng)
    root = state_dir(home, profile) / "programs"
    names = [f"seedprog_{_PROGRAM_TOPICS[i % len(_PROGRAM_TOPICS)]}_{i:03d}" for i in range(scale.program_packages)]
    modules = 0
    for index, name in enumerate(names):
        package = root / name
        package.mkdir(parents=True, exist_ok=True)
        entry = f"{_PROGRAM_TOPICS[index % len(_PROGRAM_TOPICS)]}_{index:03d}"
        helpers = [f"step_{k:02d}" for k in range(scale.program_modules)]
        following = names[(index + 1) % len(names)] if len(names) > 1 else None
        called = following.split("_", 1)[1] if following else ""
        (package / "__init__.py").write_text(
            f'"""Synthetic program {name}: {text.sentence()}"""\n'
            f"from .workflow import PROGRAM_ENTRIES, {entry}\n", encoding="utf-8")
        (package / "README.md").write_text(f"# {name}\n\n{text.reply(False)}\n", encoding="utf-8")
        calls = "\n".join(f"    notes = {h}.run_{h}(notes)" for h in helpers[:4])
        then = (f"    from {following}.workflow import {called}\n"
                f"    if len(notes) < 40:\n        notes = {called}(notes)\n") if following else ""
        workflow = (
            f'"""The {entry} workflow: {text.sentence()}"""\n'
            "from openprogram import Agent, Context\n"
            "from openprogram.runtime.agent import llm\n\n"
            f"from . import {', '.join(helpers[:4])}\n\n"
            'writer = Agent(instructions="You write the draft.", tools=[])\n'
            'reviewer = Agent(instructions="You check the facts.", tools=[])\n\n\n'
            f"def {entry}(notes: str) -> str:\n"
            f'    """{text.sentence()}"""\n'
            "    ctx = Context({\"notes\": notes})\n"
            f"{calls}\n{then}"
            "    draft = writer(\"Write the draft\", context=ctx)\n"
            "    if reviewer.choose(\"Is it ready?\", [\"yes\", \"no\"], context=ctx) == \"no\":\n"
            "        draft = llm(\"Tighten the draft\", context=ctx.derive({\"draft\": draft}))\n"
            "    return draft\n\n\n"
            f"PROGRAM_ENTRIES = [{entry}]\n")
        (package / "workflow.py").write_text(workflow, encoding="utf-8")
        modules += 2
        for k, helper in enumerate(helpers):
            after = helpers[k + 1] if k + 1 < len(helpers) else None
            body = "\n".join(rng.choice(text.code) for _ in range(rng.randint(20, 60)))
            source = (
                f'"""Step {helper} of {name}: {text.sentence()}"""\n'
                "from __future__ import annotations\n\n"
                + (f"from .{after} import run_{after}\n" if after else "")
                + f"\n\ndef run_{helper}(notes: str) -> str:\n"
                f'    """{text.sentence()}"""\n'
                + (f"    return run_{after}(notes.strip())\n" if after else "    return notes.strip()\n")
                + f"\n\n_REFERENCE = '''\n{body}\n'''\n")
            (package / f"{helper}.py").write_text(source, encoding="utf-8")
            modules += 1
    return {"packages": len(names), "modules": modules, "bytes": _size(root) if root.is_dir() else 0}


# -- OpenProgram's own conversations -----------------------------------------------

_OWN_MODELS = ("claude-sonnet-4-5", "gpt-5", "gemini-4-argon", "deepseek-v4")


def _own_child(plan: dict) -> dict:
    """In the child process, whose ``HOME`` is the temporary one: write the conversations
    through the session store, as a chat turn writes them.

    It holds the profile's worker lock while it writes, as the worker would: its
    appends go to each conversation's ``main.jsonl``, and a worker already
    running on the profile stops it."""
    from openprogram.host.worker.lock import WorkerLock

    lock = WorkerLock()
    if not lock.try_acquire():
        raise RuntimeError(f"a worker (pid {lock.holder_pid}) runs on this profile: stop it first")
    try:
        return _write_own(plan)
    finally:
        lock.release()


def _write_own(plan: dict) -> dict:
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.project import project_store
    from openprogram.state.store.session.nodes import Call, ROLE_CODE, ROLE_LLM, ROLE_USER
    from openprogram.state.store.session.session_store import default_store

    rng = random.Random(f"{plan['seed']}:own")
    text = Text(rng)
    scale = SCALES[plan["scale"]]
    now = float(plan["now"])
    projects = [project_store.resolve_project(folder) for folder in plan["folders"]]
    store = default_store()
    # Every conversation is made first, then written. Making one records it in the project
    # registry, and a registry written less than a second ago is read again on every
    # lookup (``project_store._SNAPSHOT_SETTLE_NS``): written in between, each message
    # would read the whole registry again.
    made = []
    for index in range(scale.own_conversations):
        sid = f"local_{_uuid(rng)}"
        turns = _turns(rng, index, scale.own_long, scale.own_long_turns, scale.own_turns)
        start = _start(rng, now, scale.span_days, turns)
        cjk = rng.random() < 0.2
        project = rng.choice(projects) if projects and rng.random() < 0.8 else None
        store.create_session(sid, "main", title=text.prompt(cjk)[:48], source="web", created_at=start,
                             **({"project_id": project.id} if project is not None else {}))
        made.append((sid, turns, start, cjk, project.path if project is not None else plan["home"],
                     rng.choice(_OWN_MODELS)))
    time.sleep(1.2)
    largest, largest_turns, messages = "", -1, 0
    for sid, turns, start, cjk, folder, model in made:
        SessionNodeWriter(store, sid, advance_head=False).append(Call(
            id="ROOT", created_at=start, role=ROLE_USER, output="", metadata={"display": "root"}))
        writer = SessionNodeWriter(store, sid)
        previous, at = "ROOT", start
        for _turn in range(turns):
            user_id = f"u{rng.getrandbits(48):012x}"
            writer.append(Call(id=user_id, created_at=at, role=ROLE_USER, output=text.prompt(cjk), caller="ROOT",
                               predecessor=previous, metadata={"source": "web"}))
            reply_id = f"a{rng.getrandbits(48):012x}"
            blocks, slim, tools = [], [], []
            started = at
            if rng.random() < 0.5:
                blocks.append({"type": "thinking", "text": text.thinking()})
            for _ in range(rng.choice((0, 0, 1, 2, 3))):
                kind, arguments = text.call(folder)
                call_id = f"call_{rng.getrandbits(64):016x}"
                at += rng.uniform(0.5, 10)
                result = text.output(400, 4000)
                call = {"tool": kind, "tool_call_id": call_id, "input": json.dumps(arguments, ensure_ascii=False),
                        "result": result, "is_error": False}
                blocks.append({"type": "tool", **call})
                slim.append({"id": call_id, **call})
                tools.append((call_id, kind, arguments, result, at))
            reply = text.reply(cjk)
            blocks.append({"type": "text", "text": reply})
            at += rng.uniform(3, 40)
            writer.append(Call(id=reply_id, created_at=started, role=ROLE_LLM, name=model, output=reply,
                               predecessor=user_id, metadata={
                                   "source": "web", "status": "completed", "started_at": started,
                                   "completed_at": at, "model": model, "token_model": model,
                                   "input_tokens": rng.randint(1000, 60_000), "output_tokens": rng.randint(30, 3000),
                                   "extra": json.dumps({"tool_calls": slim, "blocks": blocks},
                                                       ensure_ascii=False)}))
            for call_id, kind, arguments, result, when in tools:
                writer.append(Call(id=f"{reply_id}_t_{call_id}", created_at=when, role=ROLE_CODE, name=kind,
                                   input=arguments, output=result, caller=reply_id,
                                   metadata={"tool_call_id": call_id, "is_error": False, "status": "completed"}))
            messages += 2 + len(tools)
            previous = reply_id
            at += rng.uniform(30, 600)
        # Its last activity, not when it was written here (only the time: the registry is written once, at the end).
        store.update_session(sid, updated_at=at)
        if turns > largest_turns:
            largest, largest_turns = sid, turns
    store.close()
    return {"conversations": scale.own_conversations, "projects": len(projects), "messages": messages,
            "largest_session_id": largest, "largest_turns": largest_turns}


def _seed_own(home: Path, profile: str, scale: Scale, seed: int, now: float, folders: list[Path]) -> dict:
    plan = {"home": str(home), "scale": scale.name, "seed": seed, "now": now,
            "folders": [str(folder) for folder in folders[:scale.own_projects]]}
    environment = worker_environment(home, profile)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(REPOSITORY), *filter(None, [environment.get("PYTHONPATH")])])
    environment["PYTHONIOENCODING"] = "utf-8"
    done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--own-child", json.dumps(plan)],
                          cwd=str(REPOSITORY), env=environment, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if done.returncode != 0:
        raise RuntimeError(f"writing OpenProgram's conversations failed:\n{done.stderr[-4000:]}")
    found = json.loads(done.stdout.strip().splitlines()[-1])
    found["bytes"] = _size(state_dir(home, profile) / "projects")
    return found


# -- the whole user ----------------------------------------------------------------


def _inside_repository(path: Path) -> bool:
    """Whether ``path`` lies in a Git working tree, whose Git a worker's Programs pass would use."""
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return True
    return False


def seed(home: Path, profile: str, *, scale: str = "large", seed: int = 0, now: float | None = None) -> dict:
    """Write a synthetic user into ``home`` for ``profile``; what was written, and how long it took.

    ``home`` should be an empty temporary folder outside any Git working tree
    (the worker's Programs pass asks Git about each package). ``now`` is the
    time the conversations end before (``time.time()`` by default); with it
    given, two runs of one ``seed`` write the same conversations, ids and text
    (the paths in them name ``home``, and OpenProgram gives its projects ids
    of its own). The result counts
    each kind and its bytes, and names ``largest_session_id``: the OpenProgram
    conversation with the most turns, for the caller to open."""
    began = time.monotonic()
    if scale not in SCALES:
        raise ValueError(f"unknown scale {scale!r}: {', '.join(SCALES)}")
    if not profile or not re.fullmatch(r"[A-Za-z0-9_.-]+", profile):
        raise ValueError(f"not a profile name: {profile!r}")
    home = Path(home).resolve()
    if _inside_repository(home):
        raise ValueError(f"{home} is inside a Git working tree: use a temporary folder")
    home.mkdir(parents=True, exist_ok=True)
    chosen = SCALES[scale]
    now = time.time() if now is None else float(now)
    folders = _folders(home, max(chosen.own_projects, 3))
    state_dir(home, profile).mkdir(parents=True, exist_ok=True)
    summary: dict = {"home": str(home), "profile": profile, "state_dir": str(state_dir(home, profile)),
                     "scale": scale, "seed": seed, "now": now, "sizes": asdict(chosen)}
    summary["antigravity"] = _seed_antigravity(home, chosen, seed, now, folders)
    summary["claude_code"] = _seed_claude(home, chosen, seed, now, folders)
    summary["codex"] = _seed_codex(home, chosen, seed, now, folders)
    summary["programs"] = _seed_programs(home, profile, chosen, seed)
    summary["openprogram"] = _seed_own(home, profile, chosen, seed, now, folders)
    summary["largest_session_id"] = summary["openprogram"]["largest_session_id"]
    summary["bytes"] = _size(home)
    summary["elapsed_seconds"] = round(time.monotonic() - began, 2)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("home", nargs="?", help="the temporary home to fill")
    parser.add_argument("--profile", default="load", help="the OpenProgram profile (default: load)")
    parser.add_argument("--scale", default="large", choices=sorted(SCALES))
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--now", type=float, default=None, help="the time the conversations end before")
    parser.add_argument("--own-child", default=None, help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    if options.own_child is not None:
        print(json.dumps(_own_child(json.loads(options.own_child))), flush=True)
        return 0
    if not options.home:
        parser.error("the home folder is required")
    print(json.dumps(seed(Path(options.home), options.profile, scale=options.scale, seed=options.seed,
                          now=options.now), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
