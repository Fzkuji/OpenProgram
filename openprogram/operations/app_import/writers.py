"""How each kind is found here, written and taken back.

A writer answers three questions. ``place`` sets an item's ``state``,
``target`` and the notes that follow from them. ``write`` copies it and
returns what :meth:`undo` needs, or ``None`` when nothing was to be done.
``undo`` takes the copy back and says ``undone``, ``kept`` (it was changed
here since) or ``gone`` (it is no longer here).

Two things that are here can be replaced, and the listing says so first: a
copy an earlier import made, and a setting with another value. A name that
something else has here stays with it, and the copy gets the app's name, or
that of its project, after its own. So does a command or a skill under a name
that OpenProgram uses itself (``runtime.commands.own_names``) or that another
listed one gets. ``Found.renamed`` says both names.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any, Optional

from openprogram.extensions.mcp.config import load_configs_with_revision, parse_entry, save_configs_revision
from openprogram.host._platform.filesystem import (
    deep_directory, make_staging_directory, move_folder, name_kept_by_windows, remove_tree,
)
from openprogram.host._platform.language import tr
from openprogram.runtime.commands import frontmatter
from openprogram.runtime.commands.loader import load_user, user_commands_dir
from openprogram.runtime.commands.own_names import is_own
from openprogram.state import paths, settings
from openprogram.state.files.private import PrivateAtomicWriteError, _private_atomic_update
from openprogram.state import output_style
from openprogram.state.files.text_encoding import text_of, text_or_none

from . import plugin_packages
from .found import COMMAND, NEW, PRESENT, SKILL, TAKEN, UPDATE, Found, NotImported, PartlyImported
from .journal import Journal, Run, backup_folder
from .sources import fingerprint, holds_own_work, skill_files

UNDONE, KEPT, GONE = "undone", "kept", "gone"
Undo = dict[str, Any]


def _named(name: str, suffix: str) -> str:
    return f"{name}-{suffix}"


def _before_suffix(name: str, suffix: str) -> str:
    return f"{name.removesuffix('.md')}-{suffix}.md"


def _suffix(item: Found) -> str:
    """What tells an item from another of its name: its project, else its app."""
    folder = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(item.folder).name).strip("-").lower() if item.folder else ""
    return folder or item.app


def project_at(folder: str) -> Any:
    """The project registered at ``folder``, ``None`` when there is none; nothing is registered here."""
    from openprogram.state.store.project import project_store

    here = Path(folder).resolve()
    return next((p for p in project_store.list_projects()
                 if p.path and not p.hidden and Path(p.path).expanduser().resolve() == here), None)


class Copies:
    """The kinds whose copy has a name of its own here."""

    join = staticmethod(_named)

    def name(self, item: Found) -> str:
        return item.name

    def source(self, item: Found) -> Any:
        return self.forms(item)[0]

    def forms(self, item: Found) -> tuple[Any, ...]:
        """What the copy can be: with its secrets, and without."""
        raise NotImplementedError

    def forms_here(self, item: Found) -> tuple[Any, ...]:
        """``forms`` as they are written under ``item.target``."""
        return self.forms(item)

    def called(self, item: Found, target: str) -> str:
        """What a person calls the copy at ``target``."""
        return target

    def reserved(self, item: Found, journal: Journal) -> str:
        """The code of a note when ``item.target`` is free here and yet cannot
        be used, ``""`` when it can."""
        return ""

    def here(self, name: str, item: Found) -> Any:
        """What is under ``name`` here, comparable with ``forms``; ``None`` for nothing."""
        raise NotImplementedError

    def own(self, name: str, item: Found) -> Any:
        """``here``, only where an import puts its copies."""
        return self.here(name, item)

    def digest(self, name: str, item: Found) -> str:
        return fingerprint(self.here(name, item))

    def put(self, item: Found, target: str, secret: bool, replace: bool, run: Run) -> Undo:
        raise NotImplementedError

    def undo(self, undo: Undo) -> str:
        raise NotImplementedError

    def place(self, item: Found, journal: Journal) -> None:
        known = journal.items.get(item.id) or {}
        same_source = known.get("source") == fingerprint(self.source(item))
        target = known.get("target")
        have = self.own(target, item) if target and not known.get("removed") else None
        if have is not None:
            item.target = target
            self._tell(item)
            if same_source or have in self.forms_here(item):
                item.state = PRESENT
                return
            item.state = UPDATE
            if self.digest(target, item) != known.get("written"):
                item.notes.append({"code": "edited"})
                item.suggested = False
            return
        why = ""
        for number in range(1, 10):
            suffix = _suffix(item) if number == 2 else f"{_suffix(item)}-{number}"
            item.target = self.name(item) if number == 1 else self.join(self.name(item), suffix)
            have = self.here(item.target, item)
            if have is None:
                reason = self.reserved(item, journal)
                if not reason:
                    break
            elif have in self.forms_here(item):
                item.state = PRESENT
                self._tell(item)
                return
            else:
                reason = "renamed"
            why = why or reason
        else:
            raise NotImported("name_taken", f"no free name for {self.name(item)!r}", f"{self.name(item)!r} 没有可用的名称",
                              name=self.name(item))
        self._tell(item)
        # Beside something of the person's it is added only when they say so.
        item.state = TAKEN if why == "renamed" else NEW
        if why:
            item.notes.append({"code": why, "name": self.called(item, item.target)})
        if item.state == NEW and same_source:
            item.notes.append({"code": "removed_here"})
            item.suggested = False

    def _tell(self, item: Found) -> None:
        before, after = self.called(item, self.name(item)), self.called(item, item.target)
        item.renamed = [{"from": before, "to": after}] if before != after else []

    def write(self, item: Found, secret: bool, run: Run) -> Optional[Undo]:
        self.place(item, run.journal)
        if item.state != PRESENT:
            undo = self.put(item, item.target, secret, item.state == UPDATE, run)
        else:
            undo = None
        if self.own(item.target, item) is not None:
            run.journal.items[item.id] = {"source": fingerprint(self.source(item)), "target": item.target,
                                          "written": self.digest(item.target, item)}
        return undo


# --- MCP servers ------------------------------------------------------------

#: What a person sets here for a server, and no import replaces.
_OWN = ("enabled", "always_load", "keep_running", "idle_minutes")
_IDENTITY = ("type", "command", "url", "cwd", "projects")


def _stored(config: Any) -> dict[str, Any]:
    return {key: value for key, value in config.to_storage_dict().items() if key not in _OWN}


class Servers(Copies):
    def __init__(self) -> None:
        self.read()

    def read(self) -> str:
        configs, revision = load_configs_with_revision(include_disabled=True)
        self.configs = {config.name: config for config in configs}
        return revision

    def source(self, item: Found) -> Any:
        return item.payload.written

    def forms(self, item: Found) -> tuple[Any, ...]:
        return tuple((entry.get("command") or entry.get("url"), True) for entry in (item.payload.entry, item.payload.clean))

    def here(self, name: str, item: Found) -> Any:
        have = self.configs.get(name)
        if have is None:
            return None
        project = project_at(item.folder) if item.folder else None
        serves = not have.projects or project is not None and project.id in have.projects
        return (have.url if have.is_remote else have.command, serves)

    def digest(self, name: str, item: Found) -> str:
        stored = _stored(self.configs[name])
        return fingerprint({key: stored.get(key) for key in _IDENTITY})

    def put(self, item: Found, target: str, secret: bool, replace: bool, run: Run) -> Undo:
        entry = dict(item.payload.entry if secret else item.payload.clean)
        if item.folder:
            from openprogram.state.store.project import project_store
            entry["projects"] = [project_store.resolve_project(item.folder).id]
        for attempt in range(3):
            revision = self.read()
            before = self.configs.get(target)
            if before is not None and not replace:
                raise NotImported("name_taken", f"there is a server named {target} by now", f"现在已有名为 {target} 的服务器",
                                  name=target)
            config = parse_entry(target, _merged(before, entry) if before is not None else entry)
            if config is None:
                raise ValueError(tr("not a server this app can start", "OpenProgram 无法启动这个服务器"))
            try:
                save_configs_revision([*(c for c in self.configs.values() if c.name != target), config],
                                      expected_revision=revision)
                break
            except PrivateAtomicWriteError as exc:
                if exc.code != "conflict" or attempt == 2:
                    raise
        self.read()
        return {"before": before.to_storage_dict() if before is not None else None,
                "after": fingerprint(_stored(self.configs[target]))}

    def undo(self, undo: Undo) -> str:
        name = undo["target"]
        for attempt in range(3):
            revision = self.read()
            now = self.configs.get(name)
            if now is None:
                return GONE
            if fingerprint(_stored(now)) != undo["after"]:
                return KEPT
            before = parse_entry(name, undo["before"]) if undo["before"] else None
            try:
                save_configs_revision([*(c for c in self.configs.values() if c.name != name),
                                       *([before] if before is not None else [])], expected_revision=revision)
                return UNDONE
            except PrivateAtomicWriteError as exc:
                if exc.code != "conflict" or attempt == 2:
                    raise
        return KEPT


def _merged(before: Any, entry: dict[str, Any]) -> dict[str, Any]:
    """The new version of a server, with the values and the sign-in set for it here."""
    stored = before.to_storage_dict()
    merged = {**entry, **{key: stored[key] for key in _OWN if key in stored}}
    for part in ("env", "headers"):
        kept, new = stored.get(part) or {}, entry.get(part) or {}
        merged[part] = {**kept, **{name: value or kept.get(name, "") for name, value in new.items()}}
        if any(not merged[part][name] for name in new):
            merged["enabled"] = False
    if (stored.get("auth") or {}).get("kind") not in (None, "none"):
        merged["auth"] = stored["auth"]
    return merged


# --- skills ---------------------------------------------------------------------

def slash_name(item: Found, target: str) -> str:
    """What is typed after the ``/`` for the copy of a skill or command at ``target``."""
    if item.kind == SKILL:
        return target
    stem, own = Path(item.key).stem, Path(target).stem
    # A name in the front matter counts before the file's, and gets the same ending.
    return frontmatter.parse(item.payload[0], stem).name + own.removeprefix(stem)


def promise(item: Found, journal: Journal) -> None:
    """Keep the name ``item`` is listed with from the other items of the listing."""
    if item.kind in (SKILL, COMMAND) and item.state != PRESENT:
        journal.promised.setdefault(slash_name(item, item.target).casefold(), item)


class Slash(Copies):
    """What is run as ``/name``: skills and commands, which share their names."""

    def names(self) -> set[str]:
        """The names the other of the two kinds has here, in lower case."""
        raise NotImplementedError

    def reserved(self, item: Found, journal: Journal) -> str:
        name = slash_name(item, item.target).casefold()
        if is_own(name):
            return "own_name"
        other = journal.promised.get(name)
        if other is not None and other.id != item.id and (other.kind, other.payload[0]) != (item.kind, item.payload[0]):
            return "same_name"
        return "renamed" if name in self.names() else ""


class Skills(Slash):
    def __init__(self) -> None:
        from openprogram.extensions.skills.loader import all_skills
        # A skill kept in a database has no file.
        self.folders = {s.name: Path(s.path).parent for s in all_skills() if Path(s.path).name == "SKILL.md"}
        self.commands = {command.spec.name.casefold() for command in load_user()}

    def names(self) -> set[str]:
        return self.commands

    def _folder(self, name: str) -> Path:
        from openprogram.extensions.skills.loader import user_dir
        return Path(deep_directory(user_dir())) / name

    def forms(self, item: Found) -> tuple[Any, ...]:
        return item.payload

    def here(self, name: str, item: Found) -> Any:
        own = self.own(name, item)
        return self._files(self.folders.get(name)) if own is None else own

    def own(self, name: str, item: Found) -> Any:
        return self._files(self._folder(name))  # One of a plugin or the library is not the person's to replace.

    @staticmethod
    def _files(folder: Optional[Path]) -> Any:
        if folder is None or not folder.exists():
            return None
        try:
            return skill_files(folder) or {}
        except OSError:
            return {}

    def put(self, item: Found, target: str, secret: bool, replace: bool, run: Run) -> Undo:
        if name_kept_by_windows(target) != target:
            raise NotImported("folder_name", f"no folder can be named {target!r} on this system",
                              f"此系统不能把文件夹命名为 {target!r}", name=target)
        place = self._folder(target)
        place.parent.mkdir(parents=True, exist_ok=True)
        files = item.payload[0 if secret else 1]
        # Built beside the skills folder: the skills watcher sees a whole skill or none.
        staged = Path(make_staging_directory(place.parent.parent, ".skill-import-"))
        try:
            built = staged / "skill"
            for relative, data in files.items():
                path = built / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                if os.name != "nt":
                    shutil.copymode(Path(item.source) / relative, path)  # A script stays executable.
            backup = run.set_aside(place) if replace else ""
            try:
                move_folder(built, place)
            except OSError:
                if backup:
                    move_folder(backup_folder(backup), place)
                raise
        finally:
            remove_tree(staged, ignore_errors=True)
        return {"backup": backup, "after": fingerprint(files)}

    def undo(self, undo: Undo) -> str:
        place = self._folder(undo["target"])
        if not place.is_dir():
            return GONE
        if fingerprint(skill_files(place)) != undo["after"] or holds_own_work(place):
            return KEPT
        remove_tree(place)
        if undo["backup"]:
            move_folder(backup_folder(undo["backup"]), place)
        return UNDONE


# --- files of text -----------------------------------------------------------------

class Texts(Copies):
    """Output styles, and with :class:`Commands` the commands: one Markdown file each."""

    join = staticmethod(_before_suffix)

    def root(self) -> Path:
        raise NotImplementedError

    def called(self, item: Found, target: str) -> str:
        return target.removesuffix(".md")

    def here(self, name: str, item: Found) -> Any:
        path = self.root() / name
        return (text_or_none(path) or "").strip() if path.exists() else None

    def put(self, item: Found, target: str, secret: bool, replace: bool, run: Run) -> Undo:
        path = Path(deep_directory(self.root())) / target
        path.parent.mkdir(parents=True, exist_ok=True)
        text = self.forms_here(item)[0 if secret else 1]
        before = path.read_text(encoding="utf-8", errors="replace") if replace else None
        with open(path, "w" if replace else "x", encoding="utf-8", newline="\n") as handle:
            handle.write(text + "\n")
        return {"before": before, "after": fingerprint(text)}

    def undo(self, undo: Undo) -> str:
        path = Path(deep_directory(self.root())) / undo["target"]
        if not path.is_file():
            return GONE
        if fingerprint((text_or_none(path) or "").strip()) != undo["after"]:
            return KEPT
        if undo["before"] is not None:
            path.write_text(undo["before"], encoding="utf-8", newline="\n")
        else:
            path.unlink()
        return UNDONE


class Commands(Texts, Slash):
    def __init__(self) -> None:
        from openprogram.extensions.skills.loader import all_skills
        self.taken = {name.casefold() for name in (*(s.name for s in all_skills()), *(c.spec.name for c in load_user()))}

    def root(self) -> Path:
        return user_commands_dir()

    def name(self, item: Found) -> str:
        return item.key

    def names(self) -> set[str]:
        return self.taken

    def called(self, item: Found, target: str) -> str:
        return f"/{slash_name(item, target)}"

    def forms(self, item: Found) -> tuple[Any, ...]:
        return item.payload

    def forms_here(self, item: Found) -> tuple[Any, ...]:
        if item.target == item.key:
            return item.payload
        name = slash_name(item, item.target)
        return tuple(frontmatter.named(text, name).strip() for text in item.payload)


class Styles(Texts):
    def root(self) -> Path:
        return output_style.user_dir()

    def name(self, item: Found) -> str:
        return f"{item.name}.md"

    def forms(self, item: Found) -> tuple[Any, ...]:
        return item.payload["style"]


# --- plugins -------------------------------------------------------------------------

class Plugins(Copies):
    """A plugin keeps its name, which its commands and settings are under."""

    def _folder(self, name: str) -> Path:
        from openprogram.extensions.plugins import paths as plugin_paths
        return plugin_paths.plugins_dir() / plugin_paths.sanitize_name(name)

    def source(self, item: Found) -> Any:
        return item.payload["stamp"]

    def forms(self, item: Found) -> tuple[Any, ...]:
        return (plugin_packages.digest(item.payload["folder"], item.payload["manifest"]),)

    def here(self, name: str, item: Found) -> Any:
        folder = self._folder(name)
        return plugin_packages.digest(folder) if folder.exists() else None

    def place(self, item: Found, journal: Journal) -> None:
        renamed = item.renamed
        super().place(item, journal)
        if item.state == TAKEN:
            item.target = item.name
            item.suggested = False
            item.notes[-1] = {"code": "plugin_taken"}
        item.renamed = renamed

    def put(self, item: Found, target: str, secret: bool, replace: bool, run: Run) -> Undo:
        import json

        from openprogram.extensions.plugins import loader, paths as plugin_paths, trust
        from openprogram.state.safeguards.extension_supply_chain import (
            compute_directory_sha256, get_extension_supply_chain_store,
        )

        place = self._folder(target)
        if place.exists() and not replace:
            raise NotImported("plugin_taken", f"another plugin named {target} is installed; uninstall it first",
                              f"已安装另一个名为 {target} 的插件，请先卸载它", name=target)
        if problem := trust.problem():
            raise OSError(problem)
        staged = Path(make_staging_directory(place.parent.parent, ".plugin-import-"))
        try:
            plugin_packages.copy_into(item.payload["folder"], staged / "plugin", item.payload["manifest"])
            was_on = target in loader._load_enabled()
            _unload(target)
            backup = run.set_aside(place) if replace else ""
            try:
                move_folder(staged / "plugin", place)
            except OSError:
                if backup:
                    move_folder(backup_folder(backup), place)
                raise
        finally:
            remove_tree(staged, ignore_errors=True)
        digest = compute_directory_sha256(place)
        get_extension_supply_chain_store().record_pin("plugin", target, digest, source="import")
        # One that ran its hooks in the other app was trusted there, and is chosen by name here.
        trusted = target not in trust.known()
        if trusted:
            trust.set_trust(target, "verified" if item.payload["enabled"] else "community")
        options = plugin_paths.options_dir() / f"{target}.json"
        written = ""
        if item.payload["options"] and not options.exists():
            written = json.dumps(item.payload["options"], ensure_ascii=False, indent=2)
            options.write_text(written, encoding="utf-8")
        _switch(target, was_on if replace else item.payload["enabled"])
        return {"backup": backup, "after": digest, "trusted": trusted, "options": fingerprint(written) if written else ""}

    def undo(self, undo: Undo) -> str:
        from openprogram.extensions.plugins import loader, paths as plugin_paths, trust
        from openprogram.state.safeguards.extension_supply_chain import (
            compute_directory_sha256, get_extension_supply_chain_store,
        )

        name = undo["target"]
        place = self._folder(name)
        if not place.is_dir():
            return GONE
        if compute_directory_sha256(place) != undo["after"] or (place / ".git").exists():
            return KEPT
        if problem := trust.problem():
            raise OSError(problem)
        was_on = name in loader._load_enabled()
        _unload(name)
        remove_tree(place)
        store = get_extension_supply_chain_store()
        store.remove_pin("plugin", name)
        if undo["backup"]:
            move_folder(backup_folder(undo["backup"]), place)
            store.record_pin("plugin", name, compute_directory_sha256(place), source="import")
        _switch(name, bool(undo["backup"]) and was_on)
        if undo.get("trusted"):
            trust.forget(name)  # Else another plugin of this name would have it.
        options = plugin_paths.options_dir() / f"{name}.json"
        if undo.get("options") and options.is_file() and fingerprint(text_or_none(options) or "") == undo["options"]:
            options.unlink()
        return UNDONE


def _unload(name: str) -> None:
    from openprogram.extensions.plugins import loader
    if (plugin := loader.get_plugin(name)) is not None and plugin.loaded:
        loader.unload_plugin(name)


def _switch(name: str, on: bool) -> None:
    from openprogram.extensions.plugins import loader
    enabled = loader._load_enabled()
    if (name in enabled) != on:
        loader._save_enabled(enabled | {name} if on else enabled - {name})


# --- instructions --------------------------------------------------------------

def _block(ident: str) -> re.Pattern[str]:
    name = re.escape(ident)
    return re.compile(rf"<!-- import {name} -->\n(.*?)\n<!-- /import {name} -->", re.DOTALL)


class Instructions:
    """A marked block of the global ``AGENTS.md`` for each source."""

    def __init__(self) -> None:
        from openprogram.runtime.context.prompt_assembly.agents_md import global_path
        self.text = text_or_none(global_path()) or ""

    def place(self, item: Found, journal: Journal) -> None:
        from openprogram.runtime.context.prompt_assembly.agents_md import MAX_BYTES
        item.target = "AGENTS.md"
        known = journal.items.get(item.id) or {}
        same_source = known.get("source") == fingerprint(item.payload[0])
        block = _block(item.id).search(self.text)
        if self._present(item, self.text, block) or block and same_source:
            item.state = PRESENT
            return
        if block:
            item.state = UPDATE
            if fingerprint(block[1]) != known.get("written"):
                item.notes.append({"code": "edited"})
                item.suggested = False
        elif same_source:
            item.notes.append({"code": "removed_here"})
            item.suggested = False
        size = len(self.text.encode("utf-8")) + len(item.payload[1].encode("utf-8"))
        if size > MAX_BYTES:
            item.notes.append({"code": "size", "kilobytes": round(size / 1024), "limit": MAX_BYTES // 1024})

    @staticmethod
    def _present(item: Found, lines: str, block: Optional[re.Match[str]]) -> bool:
        """Whether ``lines`` say all of the item and no more of it: a text from which something was
        deleted there is a part of the block brought over before."""
        return block[1] in item.payload if block else any(text in lines for text in item.payload)

    def write(self, item: Found, secret: bool, run: Run) -> Optional[Undo]:
        text = item.payload[0 if secret else 1]
        added = f"<!-- import {item.id} -->\n{text}\n<!-- /import {item.id} -->"
        before: Optional[str] = None
        present = False

        def update(lines: str) -> str:
            nonlocal before, present
            block = _block(item.id).search(lines)
            if self._present(item, lines, block):
                present = True
                return lines
            if block:
                before = block[1]
                return lines[:block.start()] + added + lines[block.end():]
            return (lines.rstrip() + "\n\n" if lines.strip() else "") + added + "\n"

        self._change(update)
        run.journal.items[item.id] = {"source": fingerprint(item.payload[0]), "target": "AGENTS.md",
                                      "written": fingerprint(text)}
        return None if present else {"ident": item.id, "before": before, "after": fingerprint(text)}

    def undo(self, undo: Undo) -> str:
        said = GONE

        def update(lines: str) -> str:
            nonlocal said
            block = _block(undo["ident"]).search(lines)
            if block is None:
                return lines
            if fingerprint(block[1]) != undo["after"]:
                said = KEPT
                return lines
            said = UNDONE
            if undo["before"] is not None:
                return lines[:block.start(1)] + undo["before"] + lines[block.end(1):]
            rest = lines[:block.start()].rstrip() + "\n\n" + lines[block.end():].strip()
            return rest.strip() + "\n" if rest.strip() else ""

        self._change(update)
        return said

    def _change(self, update: Any) -> None:
        from openprogram.runtime.context.prompt_assembly.agents_md import global_path
        path = global_path()
        if path.is_symlink():
            raise NotImported("link", f"{path} is a link to another file; add the text there yourself",
                              f"{path} 是指向另一个文件的链接，请自行在那里添加文本", path=str(path))

        def change(raw: bytes | None) -> bytes:
            lines = text_of(raw or b"")
            new = update(lines)
            if new == lines:
                return raw or b""
            return (new.replace("\n", "\r\n") if b"\r\n" in (raw or b"") else new).encode("utf-8")

        _private_atomic_update(path, change, root=paths.get_state_dir())


# --- a project's rule files ---------------------------------------------------------

class RuleFiles:
    """Read where they are: what is kept is that the project uses them."""

    def place(self, item: Found, _journal: Journal) -> None:
        from openprogram.runtime.context.prompt_assembly import project_rules
        project = project_at(item.folder)
        item.target = item.name
        if project is not None and item.payload.path in project_rules.chosen_paths(project.id):
            item.state = PRESENT

    def write(self, item: Found, _secret: bool, _run: Run) -> Optional[Undo]:
        from openprogram.runtime.context.prompt_assembly import project_rules
        from openprogram.state.store.project import project_store
        project = project_store.resolve_project(item.folder)
        if item.payload.path in project_rules.chosen_paths(project.id):
            return None
        project_rules.choose(project.id, [item.payload.path], True)
        return {"project": project.id, "path": item.payload.path}

    def undo(self, undo: Undo) -> str:
        from openprogram.runtime.context.prompt_assembly import project_rules
        if undo["path"] not in project_rules.chosen_paths(undo["project"]):
            return GONE
        project_rules.choose(undo["project"], [undo["path"]], False)
        return UNDONE


# --- memory ----------------------------------------------------------------------

def pending(item: Found, journal: Journal) -> list[tuple[str, str]]:
    """The records not brought over yet, each with its secrets and without."""
    done = journal.memory.get(item.id) or []
    return [record for record in item.payload["records"] if fingerprint(record[0]) not in done]


class Memories:
    """A memory is read into every prompt: it never takes a secret with it."""

    def place(self, item: Found, journal: Journal) -> None:
        records = pending(item, journal)
        item.detail = str(len(records) or len(item.payload["records"]))
        item.state = NEW if records else PRESENT

    def write(self, item: Found, _secret: bool, run: Run) -> Optional[Undo]:
        from openprogram.models.gateway.mcp import memory
        journal = run.journal
        records = pending(item, journal)
        if not records:
            return None
        folder = item.payload["folder"]
        caller = self._caller(item.app, folder)
        texts = [text if caller.project or not folder else f"In {folder}: {text}" for _source, text in records]
        kind = memory.PROFILE if item.payload["about_user"] else memory.FACT
        done = journal.memory.setdefault(item.id, [])
        item.target = caller.project.name if caller.project else "memory"
        saved: Undo = {"item": item.id, "app": item.app, "folder": folder, "ids": [], "digests": []}
        for start in range(0, len(texts), memory.RECORDS_AT_ONCE):
            end = start + memory.RECORDS_AT_ONCE
            try:
                saved["ids"] += memory.save_records(caller, texts[start:end], kind) or []
            except Exception as exc:
                if not start:
                    raise
                raise PartlyImported(
                    saved, "memory_partly", f"{start} of {len(texts)} records were saved; import it again for the "
                    f"rest: {exc}", f"已保存 {len(texts)} 条记录中的 {start} 条，请再次导入其余记录：{exc}", saved=str(start), records=str(len(texts)), reason=str(exc)) from exc
            # Kept after each part: one that fails later does not save these twice.
            digests = [fingerprint(source) for source, _text in records[start:end]]
            saved["digests"] += digests
            done.extend(digests)
            journal.save()
        return saved

    def _caller(self, app: str, folder: str) -> Any:
        from openprogram.models.gateway.mcp import memory
        caller = memory.Caller()
        caller.agent = app
        if folder:
            caller.project = memory.project_of(folder)
        return caller

    def undo(self, undo: Undo) -> str:
        from openprogram.models.gateway.mcp import memory, serve
        caller = self._caller(undo["app"], undo["folder"])
        forgotten = 0
        for ident in undo["ids"]:
            try:
                memory.forget(caller, {"id": ident})
                forgotten += 1
            except serve.ToolFailed:
                continue  # Merged into another record, or removed, since.
        journal = Journal()
        kept = [digest for digest in journal.memory.get(undo["item"], []) if digest not in undo["digests"]]
        journal.memory[undo["item"]] = kept
        journal.save()
        return UNDONE if forgotten == len(undo["ids"]) else KEPT if forgotten else GONE


# --- settings ----------------------------------------------------------------------

def _config() -> dict[str, Any]:
    from openprogram.state.user.config import read_config
    return read_config() or {}


class Values:
    """One setting of ``state.settings``, or of a project's ``settings.json`` when ``item.folder`` is set."""

    def place(self, item: Found, _journal: Journal) -> None:
        key, value = item.payload["key"], item.payload["value"]
        item.target = key
        if item.folder:
            from openprogram.state.store.project import project_store

            project = project_at(item.folder)
            current = project_store.load_project_settings(project.id).get(key) if project is not None else None
            if current is not None and str(current).casefold() == str(value).casefold():
                item.state = PRESENT
            elif current is not None:
                item.state = TAKEN
                item.notes.append({"code": "replaces", "value": str(current)})
            return
        current = settings.setting_value(key)
        if str(current).casefold() == str(value).casefold():
            item.state = PRESENT
        elif current != next((spec.default for spec in settings.SETTINGS if spec.key == key), None):
            item.state = TAKEN
            item.notes.append({"code": "replaces", "value": str(current)})

    def write(self, item: Found, _secret: bool, _run: Run) -> Optional[Undo]:
        key, value = item.payload["key"], item.payload["value"]
        if item.folder:
            from openprogram.state.store.project import project_store

            project = project_store.resolve_project(item.folder)
            stored = project_store.load_project_settings(project.id)
            before = stored.get(key)
            if before is not None and str(before).casefold() == str(value).casefold():
                return None
            stored[key] = value
            project_store.save_project_settings(project.id, stored)
            return {"project": project.id, "key": key, "before": before, "after": value}
        if key == "agent.output_style":
            value = next((s for s in output_style.list_styles() if s.casefold() == value.casefold()), None)
            if value is None:
                raise NotImported("style_first", "choose the output style of that name as well", "请同时选择同名的输出风格")
        before = settings.setting_value(key)
        if before == value:
            return None
        self._set(key, value)
        return {"key": key, "before": before, "after": value}

    def undo(self, undo: Undo) -> str:
        if "project" in undo:
            from openprogram.state.store.project import project_store

            stored = project_store.load_project_settings(undo["project"])
            if stored.get(undo["key"]) != undo["after"]:
                return KEPT
            if undo["before"] is None:
                stored.pop(undo["key"], None)
            else:
                stored[undo["key"]] = undo["before"]
            project_store.save_project_settings(undo["project"], stored)
            return UNDONE
        if settings.setting_value(undo["key"]) != undo["after"]:
            return KEPT
        self._set(undo["key"], undo["before"])
        return UNDONE

    def _set(self, key: str, value: Any) -> None:
        outcome = settings.set_setting(key, value)
        if outcome.get("error"):
            raise ValueError(outcome["error"])


class Models:
    """The model a new conversation starts on."""

    def place(self, item: Found, _journal: Journal) -> None:
        from openprogram.models.providers.catalog.last_used import read_last_pick
        current = read_last_pick()
        item.target = "/".join(item.payload["model"])
        if current == item.payload["model"]:
            item.state = PRESENT
        elif current is not None:
            item.state = TAKEN
            item.notes.append({"code": "replaces", "value": current[1]})

    def write(self, item: Found, _secret: bool, _run: Run) -> Optional[Undo]:
        from openprogram.models.providers.catalog.last_used import read_last_pick, record_last_used_model
        if read_last_pick() == item.payload["model"]:
            return None
        before = _config().get("last_used_model")
        record_last_used_model(*item.payload["model"])
        return {"before": before, "after": _config().get("last_used_model")}

    def undo(self, undo: Undo) -> str:
        from openprogram.state.user.config import update_config
        said = KEPT

        def back(config: dict[str, Any]) -> None:
            nonlocal said
            if config.get("last_used_model") == undo["after"]:
                config["last_used_model"] = undo["before"] or {}
                said = UNDONE

        update_config(back)
        return said


class PermissionRules:
    def _have(self, config: dict[str, Any], behavior: str) -> list[str]:
        tools = config.get("tools")
        rules = tools.get("permission_rules") if isinstance(tools, dict) else None
        have = rules.get(behavior) if isinstance(rules, dict) else None
        return [str(rule) for rule in have] if isinstance(have, list) else []

    def _put(self, config: dict[str, Any], behavior: str, rules: list[str]) -> None:
        tools = config.get("tools") if isinstance(config.get("tools"), dict) else {}
        kept = tools.get("permission_rules") if isinstance(tools.get("permission_rules"), dict) else {}
        config["tools"] = {**tools, "permission_rules": {**kept, behavior: rules}}

    def _have_project(self, stored: dict[str, Any], behavior: str) -> list[str]:
        rules = stored.get("permission_rules")
        have = rules.get(behavior) if isinstance(rules, dict) else None
        return [str(rule) for rule in have] if isinstance(have, list) else []

    def _put_project(self, stored: dict[str, Any], behavior: str, rules: list[str]) -> None:
        kept = stored.get("permission_rules") if isinstance(stored.get("permission_rules"), dict) else {}
        updated = {**kept, behavior: rules}
        if any(updated.values()):
            stored["permission_rules"] = updated
        else:
            stored.pop("permission_rules", None)

    def place(self, item: Found, _journal: Journal) -> None:
        if item.folder:
            from openprogram.state.store.project import project_store

            item.target = "permission_rules"
            project = project_at(item.folder)
            have = self._have_project(project_store.load_project_settings(project.id), item.payload["behavior"]) \
                if project is not None else []
            item.state = PRESENT if all(rule in have for rule in item.payload["rules"]) else NEW
            return
        item.target = "tools.permission_rules"
        have = self._have(_config(), item.payload["behavior"])
        item.state = PRESENT if all(rule in have for rule in item.payload["rules"]) else NEW

    def write(self, item: Found, _secret: bool, _run: Run) -> Optional[Undo]:
        self.place(item, _run.journal)
        if item.state == PRESENT:
            return None
        behavior = item.payload["behavior"]
        if item.folder:
            from openprogram.state.store.project import project_store

            project = project_store.resolve_project(item.folder)
            stored = project_store.load_project_settings(project.id)
            have = self._have_project(stored, behavior)
            added = [rule for rule in dict.fromkeys(item.payload["rules"]) if rule not in have]
            if not added:
                return None
            self._put_project(stored, behavior, [*have, *added])
            project_store.save_project_settings(project.id, stored)
            return {"project": project.id, "behavior": behavior, "rules": added}
        from openprogram.state.user.config import update_config
        added = []

        def add(config: dict[str, Any]) -> None:
            have = self._have(config, behavior)
            added.extend(rule for rule in dict.fromkeys(item.payload["rules"]) if rule not in have)
            self._put(config, behavior, [*have, *added])

        update_config(add)
        return {"behavior": behavior, "rules": added} if added else None

    def undo(self, undo: Undo) -> str:
        if "project" in undo:
            from openprogram.state.store.project import project_store

            stored = project_store.load_project_settings(undo["project"])
            have = self._have_project(stored, undo["behavior"])
            left = [rule for rule in have if rule not in undo["rules"]]
            if len(have) == len(left):
                return GONE
            self._put_project(stored, undo["behavior"], left)
            project_store.save_project_settings(undo["project"], stored)
            return UNDONE
        from openprogram.state.user.config import update_config
        removed = 0

        def take(config: dict[str, Any]) -> None:
            nonlocal removed
            have = self._have(config, undo["behavior"])
            left = [rule for rule in have if rule not in undo["rules"]]
            removed = len(have) - len(left)
            if removed:
                self._put(config, undo["behavior"], left)

        update_config(take)
        return UNDONE if removed else GONE


class Hooks:
    """Entries of the setting ``hooks``, which a running worker reads again by itself."""

    def _have(self, config: dict[str, Any], event: str) -> list[Any]:
        hooks = config.get("hooks")
        entries = hooks.get(event) if isinstance(hooks, dict) else None
        return entries if isinstance(entries, list) else []

    def _put(self, config: dict[str, Any], event: str, entries: list[Any]) -> None:
        hooks = {**(config.get("hooks") if isinstance(config.get("hooks"), dict) else {}), event: entries}
        config["hooks"] = {name: value for name, value in hooks.items() if value}

    @staticmethod
    def _at(have: list[Any], entry: dict[str, Any]) -> int:
        """Where ``entry`` is in the list, switched on or off; -1 when it is not."""
        plain = [{k: v for k, v in e.items() if k != "enabled"} if isinstance(e, dict) else e for e in have]
        return plain.index(entry) if entry in plain else -1

    def record(self, item: Found) -> dict[str, Any]:
        return {"event": item.payload["event"], "entry": item.payload["entry"]}

    def former(self, item: Found) -> Optional[dict[str, Any]]:
        return self._former(item, item.payload["journal"], self._have(_config(), item.payload["event"]))

    def _former(self, item: Found, journal: Journal, have: list[Any]) -> Optional[dict[str, Any]]:
        """The entry an earlier import made of a hook this one took the place of in its app."""
        event, matcher = item.payload["event"], item.payload["entry"].get("matcher")
        for ident, known in journal.items.items():
            entry = known.get("entry")
            if (isinstance(entry, dict) and ident.startswith(f"{item.app}/{item.kind}/") and ident not in journal.listed
                    and known.get("event") == event and entry.get("matcher") == matcher and self._at(have, entry) >= 0):
                return entry
        return None

    def place(self, item: Found, journal: Journal) -> None:
        item.target = item.payload["event"]
        have = self._have(_config(), item.payload["event"])
        if self._at(have, item.payload["entry"]) >= 0:
            item.state = PRESENT
        else:
            item.state = UPDATE if self._former(item, journal, have) else NEW
            item.payload["journal"] = journal

    def write(self, item: Found, secret: bool, run: Run) -> Optional[Undo]:
        from openprogram.state.user.config import update_config
        event, entry = item.payload["event"], item.payload["entry"]
        if item.secrets and not secret:
            raise NotImported("hook_secret", "it does not run without its secret; copy it with the secret, or not at all",
                              "没有密钥它无法运行；请连同密钥一起导入，或不导入它")
        have = self._have(_config(), event)
        if self._at(have, entry) >= 0:
            return None
        problem = settings._validate_hooks({event: [entry]})
        if problem:
            raise ValueError(problem)
        former = self._former(item, run.journal, have)

        def put(config: dict[str, Any]) -> None:
            entries = list(self._have(config, event))
            at = self._at(entries, former) if former else -1
            if at >= 0:
                entries[at] = {**entry, **({"enabled": False} if entries[at].get("enabled") is False else {})}
            else:
                entries.append(entry)
            self._put(config, event, entries)

        update_config(put)
        run.journal.items[item.id] = self.record(item)
        return {**self.record(item), "before": former}

    def undo(self, undo: Undo) -> str:
        from openprogram.state.user.config import update_config
        said = GONE

        def take(config: dict[str, Any]) -> None:
            nonlocal said
            left = list(self._have(config, undo["event"]))
            at = self._at(left, undo["entry"])
            if at >= 0:
                # Switched on or off as the entry is now: what a person switched off stays off.
                off = {"enabled": False} if left[at].get("enabled") is False else {}
                left[at:at + 1] = [{**undo["before"], **off}] if undo.get("before") else []
                self._put(config, undo["event"], left)
                said = UNDONE

        update_config(take)
        return said
