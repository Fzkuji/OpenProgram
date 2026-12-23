"""What is here already, and the copying of what the person chose.

Two things that are here can be replaced, and the listing says so first: an
instructions block of an earlier import whose source has changed, and a
setting with another value. A name that something else has here stays with
it, and the copy gets the app's name after its own.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from openprogram.extensions.mcp.config import load_configs_with_revision, parse_entry, save_configs_revision
from openprogram.host._platform.filesystem import (
    deep_directory, make_staging_directory, move_folder, name_kept_by_windows, read_json_or_none, remove_tree,
    write_json_atomic,
)
from openprogram.state import paths, settings
from openprogram.state.files.private import PrivateAtomicWriteError, _private_atomic_update
from openprogram.state.files.text_encoding import decoded, text_or_none
from openprogram.state.user import output_style

from .found import (
    COMMAND, INSTRUCTIONS, MCP, MEMORY, NEW, PRESENT, SETTING, SKILL, TAKEN, APPS, Found,
)
from .sources import READERS, Unreadable, fingerprint, skill_files

_log = logging.getLogger(__name__)
_bringing = threading.Lock()

#: Which records of memory were brought over, by their digest: the memory
#: agents rewrite the text, so what is here cannot be compared with the source.
LEDGER = Path("imports") / "app-setup.json"
#: Written in this order: a setting may name a style, a memory belong to a project.
_ORDER = (MCP, SKILL, COMMAND, INSTRUCTIONS, SETTING, MEMORY)

#: What is under a name here: nothing, the same thing, or something else.
Holds = Callable[[str], Optional[bool]]


def scan() -> dict[str, Any]:
    """Everything the other apps have, with what of it is here already."""
    items, unreadable = _found()
    return {"items": [item.shown() for item in items], "unreadable": list(unreadable)}


def bring(ids: Iterable[str], with_secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Copy the items ``ids``; ``with_secrets`` names those whose secrets are copied too.

    ``results`` says of each what became of it (``added``, ``present``,
    ``failed``), and ``servers`` which MCP servers are new in the
    configuration, for a running worker to start.
    """
    wanted, secret = set(ids), set(with_secrets)
    results, servers = [], []
    with _bringing:
        items, _unreadable = _found()
        chosen = sorted((i for i in items if i.id in wanted), key=lambda i: _ORDER.index(i.kind))
        for item in chosen:
            result = {"id": item.id, "app": item.app, "kind": item.kind, "name": item.name, "status": "added"}
            try:
                target = _WRITERS[item.kind](item, item.id in secret)
            except Exception as exc:  # noqa: BLE001 - one item that fails leaves the others
                _log.warning("setup import: %s failed", item.id, exc_info=True)
                result.update(status="failed", error=str(exc) or type(exc).__name__)
            else:
                if target is None:
                    result["status"] = "present"
                else:
                    result["target"] = target
                    if item.kind == MCP:
                        servers.append(target)
            results.append(result)
        missing = wanted - {item.id for item in chosen}
        results += [{"id": i, "status": "failed", "error": "no longer there"} for i in sorted(missing)]
        if any(r["status"] == "added" and r.get("kind") in (SKILL, COMMAND) for r in results):
            from openprogram.runtime.commands import registry
            registry.reload()
    return {"results": results, "servers": servers}


def _found() -> tuple[list[Found], Unreadable]:
    unreadable = Unreadable()
    items: dict[str, Found] = {}
    for app, read in READERS.items():
        try:
            for item in read(unreadable):
                items.setdefault(item.id, item)
        except Exception:  # noqa: BLE001 - one app with an unknown layout leaves the others
            _log.warning("setup import: %s is not read to the end", app, exc_info=True)
            unreadable.append({"app": app, "path": ""})
    styles = {i.name.casefold() for i in items.values() if i.kind == SETTING and "style" in i.payload}
    listed: list[Found] = []
    first: dict[tuple[str, str], str] = {}
    here = _Here()
    for item in items.values():
        if item.kind == SETTING and item.payload.get("key") == "agent.output_style":
            known = {name.casefold() for name in output_style.list_styles()}
            if item.payload["value"].casefold() not in known | styles:
                continue  # A style of the app itself, whose text is not on this computer.
        try:
            here.place(item)
        except ValueError:
            item.state = TAKEN  # Copying it says which name is not free.
        content = (item.kind, fingerprint(_content(item)))
        if item.state != PRESENT:
            item.same_as = first.get(content, "")
            first.setdefault(content, APPS[item.app])
        listed.append(item)
    return listed, unreadable


def _content(item: Found) -> Any:
    """What makes two items the same thing."""
    if item.kind == MCP:
        entry = item.payload.entry
        return entry.get("command") or entry.get("url")
    if item.kind in (SKILL, COMMAND, INSTRUCTIONS):
        return item.payload[0]
    return item.id


def _placed(name: str, app: str, holds: Holds, join: Callable[[str, str], str] = "{}-{}".format) -> tuple[str, str]:
    """The name an item gets here, and its state."""
    for number in range(1, 10):
        candidate = name if number == 1 else join(name, app if number == 2 else f"{app}-{number}")
        held = holds(candidate)
        if held is None:
            return candidate, NEW if number == 1 else TAKEN
        if held:
            return candidate, PRESENT
    raise ValueError(f"no free name for {name!r}")


class _Here:
    """What this app has, read once for a listing."""

    def __init__(self) -> None:
        self.servers = {c.name: c for c in load_configs_with_revision(include_disabled=True)[0]}
        self.skills = _skill_folders()
        self.instructions = _instructions_text()
        self.ledger = _ledger()

    def place(self, item: Found) -> None:
        """Set the item's ``state`` and ``target``, and the notes that follow from them."""
        if item.kind == MCP:
            item.target, item.state = _placed(item.name, item.app, _holds_server(item, self.servers))
        elif item.kind == SKILL:
            item.target, item.state = _placed(item.name, item.app, _holds_skill(item, self.skills))
        elif item.kind == COMMAND:
            item.target, item.state = _placed(item.key, item.app, _holds_text(_commands_dir(), item.payload),
                                              _before_suffix)
        elif item.kind == INSTRUCTIONS:
            self._instructions(item)
        elif item.kind == MEMORY:
            pending = _pending(item, self.ledger)
            item.detail = str(len(pending) or len(item.payload["records"]))
            item.state = NEW if pending else PRESENT
        else:
            _place_setting(item)
        if item.state == TAKEN and item.kind in (MCP, SKILL, COMMAND):
            item.notes.append({"code": "renamed", "name": item.target})

    def _instructions(self, item: Found) -> None:
        from openprogram.runtime.context.prompt_assembly.agents_md import MAX_BYTES
        item.target = "AGENTS.md"
        if any(text in self.instructions for text in item.payload):
            item.state = PRESENT
            return
        if _block(item.id).search(self.instructions):
            item.state = TAKEN
            item.notes.append({"code": "changed"})
        size = len(self.instructions.encode("utf-8")) + len(item.payload[1].encode("utf-8"))
        if size > MAX_BYTES:
            item.notes.append({"code": "size", "kilobytes": round(size / 1024), "limit": MAX_BYTES // 1024})


# --- MCP servers ------------------------------------------------------------

def _holds_server(item: Found, servers: dict[str, Any]) -> Holds:
    entries = (item.payload.entry, item.payload.clean)

    def holds(name: str) -> Optional[bool]:
        have = servers.get(name)
        if have is None:
            return None
        return any(have.url == e.get("url") if have.is_remote else have.command == e.get("command") for e in entries)
    return holds


def _bring_server(item: Found, with_secrets: bool) -> Optional[str]:
    for attempt in range(3):
        configs, revision = load_configs_with_revision(include_disabled=True)
        target, state = _placed(item.name, item.app, _holds_server(item, {c.name: c for c in configs}))
        if state == PRESENT:
            return None
        config = parse_entry(target, item.payload.entry if with_secrets else item.payload.clean)
        if config is None:
            raise ValueError("not a server this app can start")
        try:
            save_configs_revision([*configs, config], expected_revision=revision)
            return target
        except PrivateAtomicWriteError as exc:
            if exc.code != "conflict" or attempt == 2:
                raise
    return None


# --- skills, commands and output styles --------------------------------------

def _skill_folders() -> dict[str, Path]:
    from openprogram.extensions.skills.loader import all_skills
    # A skill kept in a database has no file.
    return {s.name: Path(s.path).parent for s in all_skills() if Path(s.path).name == "SKILL.md"}


def _holds_skill(item: Found, skills: dict[str, Path]) -> Holds:
    from openprogram.extensions.skills.loader import user_dir

    def holds(name: str) -> Optional[bool]:
        folder = skills.get(name) or deep_directory(user_dir()) / name
        if not folder.exists():
            return None
        try:
            return skill_files(folder) in item.payload
        except OSError:
            return False
    return holds


def _bring_skill(item: Found, with_secrets: bool) -> Optional[str]:
    from openprogram.extensions.skills.loader import user_dir
    target, state = _placed(item.name, item.app, _holds_skill(item, _skill_folders()))
    if state == PRESENT:
        return None
    if name_kept_by_windows(target) != target:
        raise ValueError(f"no folder can be named {target!r} on this system")
    root = deep_directory(user_dir())
    root.mkdir(parents=True, exist_ok=True)
    # Built beside the skills folder: the skills watcher sees a whole skill or none.
    staged = Path(make_staging_directory(root.parent, ".skill-import-"))
    try:
        built = staged / "skill"
        for relative, data in item.payload[0 if with_secrets else 1].items():
            path = built / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if os.name != "nt":
                shutil.copymode(Path(item.source) / relative, path)  # A script stays executable.
        move_folder(built, root / target)
    finally:
        remove_tree(staged, ignore_errors=True)
    return target


def _commands_dir() -> Path:
    from openprogram.runtime.commands.loader import user_commands_dir
    return user_commands_dir()


def _before_suffix(name: str, app: str) -> str:
    return f"{name.removesuffix('.md')}-{app}.md"


def _holds_text(root: Path, texts: tuple[str, str]) -> Holds:
    def holds(name: str) -> Optional[bool]:
        path = root / name
        if not path.exists():
            return None
        have = (text_or_none(path) or "").strip()
        return have in texts
    return holds


def _bring_text(root: Path, name: str, item: Found, texts: tuple[str, str], with_secrets: bool) -> Optional[str]:
    target, state = _placed(name, item.app, _holds_text(root, texts), _before_suffix)
    if state == PRESENT:
        return None
    path = Path(deep_directory(root)) / target
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8", newline="\n") as handle:
        handle.write(texts[0 if with_secrets else 1] + "\n")
    return target


def _bring_command(item: Found, with_secrets: bool) -> Optional[str]:
    return _bring_text(_commands_dir(), item.key, item, item.payload, with_secrets)


# --- instructions --------------------------------------------------------------

def _instructions_text() -> str:
    from openprogram.runtime.context.prompt_assembly.agents_md import global_path
    return text_or_none(global_path()) or ""


def _block(ident: str) -> re.Pattern[str]:
    name = re.escape(ident)
    return re.compile(rf"<!-- import {name} -->\n.*?\n<!-- /import {name} -->", re.DOTALL)


def _bring_instructions(item: Found, with_secrets: bool) -> Optional[str]:
    from openprogram.runtime.context.prompt_assembly.agents_md import global_path
    path = global_path()
    if path.is_symlink():
        raise ValueError(f"{path} is a link to another file; add the text there yourself")
    text = item.payload[0 if with_secrets else 1]
    added = f"<!-- import {item.id} -->\n{text}\n<!-- /import {item.id} -->"
    present = False

    def update(raw: bytes | None) -> bytes:
        nonlocal present
        lines = decoded(raw or b"")
        if any(kept in lines for kept in item.payload):
            present = True
            return raw or b""
        if _block(item.id).search(lines):
            new = _block(item.id).sub(lambda _match: added, lines, count=1)
        else:
            new = (lines.rstrip() + "\n\n" if lines.strip() else "") + added + "\n"
        return (new.replace("\n", "\r\n") if b"\r\n" in (raw or b"") else new).encode("utf-8")

    _private_atomic_update(path, update, root=paths.get_state_dir())
    return None if present else path.name


# --- memory ----------------------------------------------------------------------

def _ledger() -> dict[str, Any]:
    kept = read_json_or_none(paths.get_state_dir() / LEDGER)
    return kept if isinstance(kept, dict) else {}


def _pending(item: Found, ledger: dict[str, Any]) -> list[tuple[str, str]]:
    done = (ledger.get("memory") or {}).get(item.id) or []
    return [record for record in item.payload["records"] if fingerprint(record[0]) not in done]


def _bring_memory(item: Found, _with_secrets: bool) -> Optional[str]:
    """A memory is read into every prompt: it never takes a secret with it."""
    from openprogram.models.gateway.mcp import memory
    ledger = _ledger()
    pending = _pending(item, ledger)
    if not pending:
        return None
    caller = memory.Caller()
    caller.agent = item.app
    folder = item.payload["folder"]
    if folder:
        caller.project = memory.project_of(folder)
    texts = [text if caller.project or not folder else f"In {folder}: {text}" for _source, text in pending]
    (paths.get_state_dir() / LEDGER).parent.mkdir(parents=True, exist_ok=True)
    kind = memory.PROFILE if item.payload["about_user"] else memory.FACT
    done = ledger.setdefault("memory", {}).setdefault(item.id, [])
    for start in range(0, len(texts), memory.RECORDS_AT_ONCE):
        end = start + memory.RECORDS_AT_ONCE
        memory.save_records(caller, texts[start:end], kind)
        # Kept after each part: one that fails later does not save these twice.
        done.extend(fingerprint(source) for source, _text in pending[start:end])
        write_json_atomic(paths.get_state_dir() / LEDGER, ledger)
    return caller.project.name if caller.project else "memory"


# --- settings ----------------------------------------------------------------------

def _place_setting(item: Found) -> None:
    payload = item.payload
    if "style" in payload:
        name, state = _placed(f"{item.name}.md", item.app, _holds_text(output_style.user_dir(), payload["style"]),
                              _before_suffix)
        item.target, item.state = name.removesuffix(".md"), state
        if state == TAKEN:
            item.notes.append({"code": "renamed", "name": item.target})
    elif "rules" in payload:
        have = _rules(payload["behavior"])
        item.state = PRESENT if all(rule in have for rule in payload["rules"]) else NEW
    else:
        current, value = settings.setting_value(payload["key"]), payload["value"]
        default = "default" if payload["key"] == "agent.output_style" else False
        if str(current).casefold() == str(value).casefold():
            item.state = PRESENT
        elif current != default:
            item.state = TAKEN
            item.notes.append({"code": "replaces", "value": str(current)})


def _rules(behavior: str) -> list[str]:
    from openprogram.state.user.config import read_config
    tools = (read_config() or {}).get("tools")
    rules = tools.get("permission_rules") if isinstance(tools, dict) else None
    have = rules.get(behavior) if isinstance(rules, dict) else None
    return [str(rule) for rule in have] if isinstance(have, list) else []


def _bring_setting(item: Found, with_secrets: bool) -> Optional[str]:
    payload = item.payload
    if "style" in payload:
        target = _bring_text(output_style.user_dir(), f"{item.name}.md", item, payload["style"], with_secrets)
        return target and target.removesuffix(".md")
    if "rules" in payload:
        return _bring_rules(payload["behavior"], payload["rules"])
    key, value = payload["key"], payload["value"]
    if key == "agent.output_style":
        value = next((s for s in output_style.list_styles() if s.casefold() == value.casefold()), None)
        if value is None:
            raise ValueError("choose the output style of that name as well")
    if settings.setting_value(key) == value:
        return None
    outcome = settings.set_setting(key, value)
    if outcome.get("error"):
        raise ValueError(outcome["error"])
    return key


def _bring_rules(behavior: str, rules: list[str]) -> Optional[str]:
    from openprogram.state.user.config import update_config
    added: list[str] = []

    def add(config: dict[str, Any]) -> None:
        tools = config.get("tools") if isinstance(config.get("tools"), dict) else {}
        kept = tools.get("permission_rules") if isinstance(tools.get("permission_rules"), dict) else {}
        have = kept.get(behavior) if isinstance(kept.get(behavior), list) else []
        added.extend(rule for rule in dict.fromkeys(rules) if rule not in have)
        config["tools"] = {**tools, "permission_rules": {**kept, behavior: [*have, *added]}}

    update_config(add)
    return "tools.permission_rules" if added else None


_WRITERS: dict[str, Callable[[Found, bool], Optional[str]]] = {
    MCP: _bring_server, SKILL: _bring_skill, COMMAND: _bring_command, INSTRUCTIONS: _bring_instructions,
    MEMORY: _bring_memory, SETTING: _bring_setting,
}
