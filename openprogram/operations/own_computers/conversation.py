"""A conversation as one file, and a conversation made of such a file.

The file is a ZIP with the record's lines (``state.store.record.export``) and
the attachments they name. What means something only on the computer it was
made on stays: its processes and runs, the sessions outside agents keep for
it, its channel, and paths. A field nobody named here does not go along.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import uuid
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.filesystem import remove_tree
from openprogram.state.store.record.files import HOME

FILE = "conversation.zip"
#: The computer and conversation this one goes on from, and the ones it went on to.
FROM, ON = "continued_from", "continued_on"
#: Set until everything of a conversation is here: no list and no search has it so long.
ARRIVING = "arriving"
_LINES = "record.jsonl"
#: The conversation's own files in a text: whether the path is in the marker of an attachment, which is JSON, and how
#: the record spelled the folder.
_FILES = re.compile(r'(@(?:preview)?json\s*\\*")?\{openprogram:conversation([a-z:]*)\}[\\/]+files[\\/]+')
_SEPARATOR = json.dumps(os.sep)[1:-1]
_FIELDS = frozenset({
    "title", "_user_titled", "title_from", "agent_id", "created", "updated", "branch", "merged_heads", "goal", "group",
    "last_prompt_tokens", "resource_limits", "rewind_edges", "pending_rewind_note", "pending_code_note", "last_branch_id",
    "provider_override", "model_override", "thinking_effort", "tools_override", "web_search", "permission_mode",
    "permission_state", "permission_rules", "sandbox_enabled", "service_tier", "harness", "harness_agent", "harness_return",
})
_SPACES = frozenset({"branch", "format", "prompt"})
_DOCUMENTS = frozenset({"todos.json", "open_work.json", "research.json"})
#: The texts of the sources and the reports of the conversation's researches.
_RESEARCH = "research/"


class NoSuchConversation(LookupError):
    pass


def store() -> Any:
    from openprogram.runtime.context.session_database import default_db
    return default_db()


def fields(session_id: str) -> dict[str, Any]:
    """The conversation's own fields; raises when there is none."""
    db = store()
    found = db.get_session(session_id)
    if found is None or not db.is_created(session_id):
        raise NoSuchConversation(session_id)
    return {**found, **(found.get("extra_meta") or {})}


def field(session_id: str, name: str) -> Any:
    try:
        return fields(session_id).get(name)
    except NoSuchConversation:
        return None


def _record(session_id: str) -> Any:
    from openprogram.state.store.record import open_record
    return open_record(session_id)


def last_number(session_id: str) -> int:
    """Grows with every message and call, so that a turn meanwhile is noticed."""
    return int(_record(session_id).read(lambda db: db.execute("SELECT COALESCE(MAX(n), 0) FROM node").fetchone()[0]))


def _goes(line: Mapping[str, Any]) -> bool:
    item = line.get("item")
    if item is None:
        return True
    space, key = item["space"], item["key"]
    return (space in _SPACES or space.startswith("x.") or space == "field" and key in _FIELDS
            or space == "document" and (key in _DOCUMENTS or key.startswith(_RESEARCH)))


def _with_texts(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {key: _with_texts(held, change) for key, held in value.items()}
    if isinstance(value, list):
        return [_with_texts(held, change) for held in value]
    return value


def _leaving(text: str, files: Any) -> str:
    """``text`` with the conversation's own folder as a mark, and slashes behind it, which name no computer."""
    text = files.portable(text)[0]
    return _FILES.sub(lambda found: f"{found[1] or ''}{HOME}{':json' if found[1] or 'json' in found[2] else ''}}}/files/",
                      text) if HOME in text else text


def _arriving(text: str) -> str:
    """The marks as the record writes them on this system: a path in a JSON string has its separators escaped."""
    return _FILES.sub(lambda found: f"{found[1] or ''}{HOME}{found[2]}}}" + (_SEPARATOR if "json" in found[2] else os.sep).join(
        ("", "files", "")), text) if HOME in text else text


def pack(session_id: str, folder: Path) -> Path:
    """Write the conversation into ``folder``. A deleted message is not in it, only its empty place."""
    from openprogram.state.store.record.export import lines

    record, path = _record(session_id), folder / FILE
    stored: set[str] = set()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
        with out.open(_LINES, "w", force_zip64=True) as text:
            for line in lines(record):
                if _goes(line):
                    if "file" not in line:
                        line = _with_texts(line, lambda text: _leaving(text, record.files))
                    text.write(json.dumps(line, ensure_ascii=False).encode("utf-8", "surrogatepass") + b"\n")
                    if "file" in line:
                        stored.add(line["file"]["stored"])
        for name in sorted(stored):
            out.write(record.files.path(name), f"files/{name}", zipfile.ZIP_STORED)
    return path


def size_of(session_id: str) -> int:
    folder = Path(_record(session_id).folder)
    return sum(path.stat().st_size for path in (folder / "record.sqlite", *_files(folder)) if path.is_file())


def _files(folder: Path) -> list[Path]:
    files = folder / "files"
    return list(files.iterdir()) if files.is_dir() else []


def new_id() -> str:
    return f"local_{uuid.uuid4().hex[:10]}"


def unpack(path: Path, session_id: str) -> None:
    """Make the conversation ``session_id`` of a file from :func:`pack`, marked as :data:`ARRIVING`.
    Nothing is left when it fails."""
    from openprogram.state.store.record import import_record
    from openprogram.state.store.record.files import is_stored_name

    folder = path.parent / "conversation"
    if folder.exists():
        remove_tree(folder)
    folder.mkdir()
    try:
        with zipfile.ZipFile(path) as packed:
            for entry in packed.infolist():
                name = entry.filename.removeprefix("files/")
                if entry.filename != _LINES and (name == entry.filename or not is_stored_name(name)):
                    raise ValueError(f"not a file of a conversation: {entry.filename!r}")
                target = folder / entry.filename
                target.parent.mkdir(exist_ok=True)
                with packed.open(entry) as source, open(target, "wb") as out:
                    if entry.filename != _LINES:
                        shutil.copyfileobj(source, out, 1024 * 1024)
                        continue
                    for line in source:
                        if HOME.encode() in line:
                            line = json.dumps(_with_texts(json.loads(line), _arriving), ensure_ascii=False).encode(
                                "utf-8", "surrogatepass") + b"\n"
                        out.write(line)
                    out.write(json.dumps({"item": {"space": "field", "key": ARRIVING, "value": True}}).encode() + b"\n")
        import_record(folder, session_id)
    finally:
        remove_tree(folder)


# --- the model and the agent it uses ------------------------------------------------------------

def uses(session_id: str) -> dict[str, str]:
    """The agent, the model and the outside agent the next turn would use, for the other computer to look for."""
    found = fields(session_id)
    return {name: str(found.get(field) or "") for name, field in (
        ("agent", "agent_id"), ("provider", "provider_override"), ("model", "model_override"), ("harness", "harness"))}


def lacking(used: Mapping[str, Any]) -> list[str]:
    """Which of :func:`uses` this computer does not have: ``agent``, ``model``, ``harness``."""
    missing = []
    agent, provider, harness = (str(used.get(name) or "") for name in ("agent", "provider", "harness"))
    if agent and agent != "main" and not _has_agent(agent):
        missing.append("agent")
    if harness and not _has_harness(harness):
        missing.append("harness")
    elif provider and not harness and not _has_provider(provider):
        missing.append("model")
    return missing


def _has_agent(agent: str) -> bool:
    from openprogram.runtime.agent_registry import manager
    return manager.get(agent) is not None


def _has_provider(provider: str) -> bool:
    from openprogram.models.providers.catalog.metadata import is_configured
    return is_configured(provider)


def _has_harness(harness: str) -> bool:
    from openprogram.runtime.harnesses import engine_for, provider_of
    from openprogram.models.providers.catalog.metadata import is_configured

    provider = provider_of(harness)
    return engine_for(provider) is not None and is_configured(str(provider))


def fit(session_id: str, missing: list[str]) -> None:
    """Without the agent or model this computer lacks, so that the next turn uses the ones chosen here."""
    db = store()
    refs = fields(session_id).get("branch_refs") or {}
    values: dict[str, Any] = {}
    if "harness" in missing:
        values.update(harness=None, harness_agent=None, harness_return=None, provider_override=None, model_override=None)
    if "model" in missing:
        values.update(provider_override=None, model_override=None)
    if "agent" in missing:
        db.update_session(session_id, agent_id="main")
        values["agent_id"] = "main"
    if values:
        for branch in [None, *refs]:
            db.update_branch_config(session_id, branch, dict(values))


def tell_the_model(session_id: str, text: str) -> None:
    """Said once, with the next message."""
    from openprogram.runtime.conversation.view_context import put_view_context
    put_view_context(session_id, "own-computers", text)


def holds_all_of(newer: str, older: str) -> bool:
    """Whether every message of ``older`` is in ``newer``."""
    ids = lambda session_id: {row[0] for row in _record(session_id).read(  # noqa: E731
        lambda db: db.execute("SELECT id FROM node").fetchall())}
    return ids(older) <= ids(newer)


def remove(session_id: str) -> None:
    store().delete_session(session_id)


__all__ = ["ARRIVING", "FILE", "FROM", "NoSuchConversation", "ON", "field", "fields", "fit", "holds_all_of", "lacking", "last_number",
           "new_id", "pack", "remove", "size_of", "store", "tell_the_model", "unpack", "uses"]
