"""Antigravity CLI's (``agy``'s) conversations: ``~/.gemini/antigravity-cli``, and each
of T3 Code's ``agy`` profiles (``external_import.antigravity.t3_homes``).

After yetone/magpie ``internal/sessions/calls_agy.go`` and ``agy.go`` (MIT
License, Copyright (c) yetone). Each conversation keeps its steps in
``brain/<id>/.system_generated/logs/transcript_full.jsonl``, one JSON object
a line; a model's step::

    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
     "created_at": "2026-10-14T06:12:41Z", "input_tokens": 702,
     "cache_read_tokens": 300, "output_tokens": 9, …}

Those are the step's own counts: ``input_tokens`` is the prompt less what
was read from the cache, and ``output_tokens`` holds the thoughts as well as
the answer. One call is one model step, keyed by its conversation and index;
agy may write a step's line again as it finishes, so the transcript is read
whole and a step counts as written last. A transcript an older agy wrote
has no token fields and counts nothing.

The step names no model: its conversation's database,
``conversations/<id>.db``, does (``antigravity_db.step_models``). That
database and its write-ahead log are part of the file's stamp, so a model
written after the step reads the calls again; a step whose model cannot be
read counts under ``agy``, unpriced. Antigravity's Orchestrator role ids
(``gemini-pro-orchestrator-argon`` …) are priced as the Gemini model each one
is (magpie ``antigravityRoles``).

The conversation's name and folder are its row of ``conversation_summaries.db``;
a subagent's conversation (its row names the one that started it) counts
toward the conversation at the top of its chain (magpie ``agyFold``).
``agy --conversation <id>`` picks a conversation up again, from any folder.
"""
from __future__ import annotations

import json
import os
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from openprogram.state.store.appended_lines import FileMark, Read
from openprogram.state.store.session.external_import import antigravity as _ag
from openprogram.state.store.session.external_import import antigravity_db

from .common import cut_prompt, in_folder, parse_ts, real_homes, started_by
from .store import Batch, Call

AGENT = "agy"
LABEL = "Antigravity CLI"
PROVIDER = "google"
#: The model a step is counted under when its conversation's database names none.
UNNAMED = "agy"

#: The Gemini model each id Antigravity's Orchestrator mode records its calls under is
#: (magpie ``antigravityRoles``, from Antigravity's models page): its prices are that model's.
ROLES = {
    "gemini-pro-orchestrator": "gemini-4-carbon",
    "gemini-pro-orchestrator-carbon": "gemini-4-carbon",
    "gemini-pro-orchestrator-argon": "gemini-4-argon",
    "gemini-pro-orchestrator-g1-pro": "gemini-4-argon",
    "gemini-pro-orchestrator-neon": "gemini-4-neon",
    "gemini-flash-worker-agy": "gemini-4-hydrogen",
}
_LEVELS = ("minimal", "low", "medium", "high", "xhigh")


def price_name(model: str) -> str:
    """The name ``model`` is priced under: an Orchestrator role id (at an effort too,
    ``…-high``) as its Gemini model; any other as it is."""
    name = model.strip().lower().rsplit("/", 1)[-1]
    if name in ROLES:
        return ROLES[name]
    base, _, level = name.rpartition("-")
    if level in _LEVELS and base.removesuffix("-extra") in ROLES:
        return ROLES[base.removesuffix("-extra")]
    return model


def homes() -> list[Path]:
    return real_homes([Path.home() / ".gemini" / "antigravity-cli", *_ag.t3_homes()])


def files(home: Path) -> Iterator[tuple[str, bool]]:
    """Each conversation's transcript under ``home``."""
    try:
        folders = sorted(p for p in (home / "brain").iterdir() if p.is_dir())
    except OSError:
        return
    for folder in folders:
        path = folder / _ag.TRANSCRIPT
        if path.is_file():
            yield str(path), True


def titles_file(home: Path) -> Path:
    return home / "conversation_summaries.db"


def titles(home: Path) -> dict[str, str]:
    """The names agy gave its conversations (a subagent's is part of its parent's)."""
    return {cid: row["title"] for cid, row in rows(home).items() if row["title"] and not row["parent"]}


def resume_command(session_id: str, cwd: str | None) -> str:
    cmd = f"agy --conversation {shlex.quote(session_id)}"
    return in_folder(cwd, cmd, started_by(AGENT))


# -- shared with the app's reader ------------------------------------------------

def database(transcript: str) -> Path:
    """The database of the conversation whose transcript is ``transcript``."""
    path = Path(transcript)
    return path.parents[4] / "conversations" / f"{path.parents[2].name}.db"


def stamp(paths: list[Path]) -> Optional[tuple[int, int]]:
    """The size of ``paths`` together and the newest of their times; None when the first is gone.
    An empty file adds nothing: an empty write-ahead log is made, and touched, whenever a program
    opens the database, a reader too."""
    size = mtime = 0
    for k, path in enumerate(paths):
        try:
            st = os.stat(path)
        except OSError:
            if k == 0:
                return None
            continue
        if k and not st.st_size:
            continue
        size += st.st_size
        mtime = max(mtime, st.st_mtime_ns)
    return size, mtime


def changed_whole(path: str, prev: FileMark, parts: list[Path]) -> bool:
    """Whether ``path`` or one of ``parts`` is another than when ``prev`` was taken; no when it is gone."""
    return stamp([Path(path), *parts]) not in (None, (prev.size, prev.mtime_ns))


def read_whole(path: str, prev: Optional[FileMark], parts: list[Path], lines: bool = True) -> Optional[Read]:
    """The whole of ``path`` again whenever it or one of ``parts`` changed."""
    now = stamp([Path(path), *parts])
    if now is None or (prev is not None and (prev.size, prev.mtime_ns) == now):
        return None
    mark = FileMark(size=now[0], mtime_ns=now[1], offset=0, guard="")
    return Read(lines=_lines(path) if lines else iter(()), restarted=True, mark=mark)


def _lines(path: str) -> Iterator[bytes]:
    try:
        with open(path, "rb") as fh:
            yield from fh
    except OSError:
        return


_rows_lock = threading.Lock()
_rows: dict[str, tuple[Optional[tuple[int, int]], dict[str, dict[str, Any]]]] = {}


def rows(home: Path) -> dict[str, dict[str, Any]]:
    """``conversation_summaries.db``'s rows, read again only when it (or its log) changed."""
    db = titles_file(home)
    now = stamp([db, Path(f"{db}-wal")])
    if now is None:
        return {}
    with _rows_lock:
        kept = _rows.get(str(db))
        if kept is not None and kept[0] == now:
            return kept[1]
    loaded = antigravity_db.summaries(home)
    with _rows_lock:
        kept = (now, loaded)
        _rows[str(db)] = kept
        return kept[1]


def first_request(transcript: Path) -> str:
    """What the person first typed in a conversation's transcript."""
    try:
        with open(transcript, "rb") as fh:
            for idx, line in enumerate(fh, 1):
                if (idx & 255) == 0:
                    time.sleep(0)
                if b'"USER_INPUT"' not in line:
                    continue
                try:
                    step = json.loads(line)
                except ValueError:
                    continue
                if isinstance(step, dict) and step.get("source") == "USER_EXPLICIT":
                    text = _ag.request_text(step.get("content"))
                    if text:
                        return text
    except OSError:
        pass
    return ""


def session_fields(cid: str, home: Path, prefix: str = "") -> tuple[str, dict[str, Any]]:
    """The session a conversation counts toward (the one at the top of its chain of
    subagents) and what its row says of that session."""
    listed = rows(home)
    top = antigravity_db.root(cid, listed, listed)
    row = listed.get(top) or {}
    return prefix + top, {"name": row.get("title") or None, "cwd": row.get("cwd")}


# -- agy's transcript ------------------------------------------------------------

def _parts(path: str) -> list[Path]:
    db = database(path)
    return [db, Path(f"{db}-wal")]


def changed(path: str, prev: FileMark) -> bool:
    return changed_whole(path, prev, _parts(path))


def read(path: str, prev: Optional[FileMark]) -> Optional[Read]:
    return read_whole(path, prev, _parts(path))


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse(path: str, lines: Iterable[bytes], state: dict, batch: Batch, main: bool) -> None:
    transcript = Path(path)
    cid, home = transcript.parents[2].name, transcript.parents[4]
    steps: dict[int, tuple[float, int, int, int]] = {}
    prompt = ""
    for idx, line in enumerate(lines, 1):
        if (idx & 255) == 0:
            time.sleep(0)
        model_step = b'"output_tokens"' in line
        if not model_step and (prompt or b'"USER_INPUT"' not in line):
            continue
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if not isinstance(step, dict) or _int(step.get("step_index")) is None:
            continue
        index = step["step_index"]
        if not prompt and step.get("source") == "USER_EXPLICIT" and step.get("type") == "USER_INPUT":
            prompt = _ag.request_text(step.get("content"))
        if not model_step or step.get("source") != "MODEL":
            continue
        ts = parse_ts(step.get("created_at"))
        given, out = _int(step.get("input_tokens")), _int(step.get("output_tokens"))
        if ts is None or given is None or out is None:
            continue
        cached = _int(step.get("cache_read_tokens")) or 0
        if given or out or cached:
            steps[index] = (ts, given, cached, out)
        else:
            steps.pop(index, None)
    session, fields = session_fields(cid, home)
    client = "t3code" if "antigravity-acp" in transcript.parts else "agy"
    own = session == cid
    batch.session(session, client=client, **fields,
                  **({"path": path, "first_prompt": cut_prompt(prompt) if prompt else None} if own else {}))
    if not steps:
        return
    models = antigravity_db.step_models(database(path))
    for index, (ts, given, cached, out) in sorted(steps.items()):
        batch.calls.append(Call(
            key=f"{cid}:{index}", session=session, ts=ts, model=models.get(index) or UNNAMED,
            client=client, input=given, cache_read=cached, output=out,
        ))
