"""The Antigravity app's own conversations: ``~/.gemini/antigravity`` (Insiders in
``antigravity-insiders``), ``conversations/<id>.db``.

After yetone/magpie ``internal/sessions/antigravity_app.go`` (MIT License,
Copyright (c) yetone). One call is a step whose metadata holds a model
call's usage (``antigravity_db.app_calls``), under the model its generator
names; the app writes its steps' rows over again as they finish, so a
database is read whole whenever it, its write-ahead log or its transcript
changed. A call whose step names the vendor's response id is that response,
whichever conversation's database holds it: a subagent's call is written in
its own database and in its parent's, and counts once. Insiders' ids stay
apart from the stable app's (``insiders-<id>``).

The name, folder and first words are as for ``agy`` (its language server is
the app's): the row of ``conversation_summaries.db`` and the transcript
beside the database. The app has no command that picks a conversation up
again from a terminal.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Iterator, Optional

from openprogram.state.store.appended_lines import FileMark, Read
from openprogram.state.store.session.external_import import antigravity as _ag
from openprogram.state.store.session.external_import import antigravity_db

from . import agy
from .common import cut_prompt, real_homes
from .store import Batch, Call

AGENT = "antigravity"
LABEL = "Antigravity"
PROVIDER = "google"
#: The model a call is counted under when its generator names none.
UNNAMED = "antigravity"
INSIDERS = "insiders-"

_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

price_name = agy.price_name
titles_file = agy.titles_file


def homes() -> list[Path]:
    gemini = Path.home() / ".gemini"
    return real_homes([gemini / "antigravity", gemini / "antigravity-insiders"])


def _prefix(home: Path) -> str:
    return INSIDERS if home.name.endswith("-insiders") else ""


def files(home: Path) -> Iterator[tuple[str, bool]]:
    try:
        found = sorted((home / "conversations").glob("*.db"))
    except OSError:
        return
    for path in found:
        if _SAFE_ID.fullmatch(path.stem) and path.is_file():
            yield str(path), True


def titles(home: Path) -> dict[str, str]:
    return {_prefix(home) + cid: name for cid, name in agy.titles(home).items()}


def resume_command(session_id: str, cwd: str | None) -> str:
    return ""


def _transcript(db: Path) -> Path:
    return db.parents[1] / "brain" / db.stem / _ag.TRANSCRIPT


def _parts(path: str) -> list[Path]:
    return [Path(f"{path}-wal"), _transcript(Path(path))]


def changed(path: str, prev: FileMark) -> bool:
    return agy.changed_whole(path, prev, _parts(path))


def read(path: str, prev: Optional[FileMark]) -> Optional[Read]:
    return agy.read_whole(path, prev, _parts(path), lines=False)


def parse(path: str, lines: Iterable[bytes], state: dict, batch: Batch, main: bool) -> None:
    db = Path(path)
    home, cid = db.parents[1], db.stem
    prefix = _prefix(home)
    session, fields = agy.session_fields(cid, home, prefix)
    client = "insiders" if prefix else "app"
    if session == prefix + cid:
        said = agy.first_request(_transcript(db)) or str((agy.rows(home).get(cid) or {}).get("preview") or "")
        batch.session(session, path=path, client=client, first_prompt=cut_prompt(said) if said else None, **fields)
    else:
        batch.session(session, client=client, **fields)
    for call in antigravity_db.app_calls(db) or []:
        key = f"{prefix}response:{call.response}" if call.response else f"{prefix}{cid}:{call.step}"
        batch.calls.append(Call(
            key=key, session=session, ts=call.at, model=call.model or UNNAMED, client=client,
            input=call.input, cache_read=call.cache_read, cache_write=call.cache_write, output=call.output,
        ))
