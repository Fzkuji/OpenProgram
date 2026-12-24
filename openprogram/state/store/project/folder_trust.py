"""Which files of a folder may run something or give the agent instructions.

A folder can bring files that take effect without the person: ``AGENTS.md``
and ``CLAUDE.md``, slash commands, agents, plugin pins, and the settings,
hooks and MCP servers an outside agent (Claude Code, Codex, ...) reads there.
In a folder opened for the first time they stay off until the person has seen
them and agreed. The answer is kept per folder in ``<state>/folder-trust.json``::

    {"version": 1, "folders": {"<folder>": {
        "path": "...", "state": "ask" | "all" | "off", "by": "person" | "update",
        "files": {"AGENTS.md": ["<sha256>"]}, "declined": {"b.md": ["<sha256>"]},
        "noted": ["sub/AGENTS.md"], "at": 1.0}}}

``ask``: a file takes effect once the person has agreed to exactly this text,
so a changed or a new one asks again; the last texts agreed to stay agreed,
as two branches may hold different ones. A text the person left out (``declined``)
stays off without another question. ``all``: every file, also later ones.
``off``: none, and no question. The folders of the projects that exist when the
file is first made are ``all`` with ``by: update``: they were used before this
question existed.

The folder of a record is the top of the git checkout, or the project's folder
outside git. A linked worktree counts as its main checkout. A folder without a
record of its own goes by the nearest one above it. Files of the home folder
itself are the person's own.

``OPENPROGRAM_TRUST_FOLDERS=1`` and the setting ``tools.review_new_folders``
turn the question off, for a computer where every folder is the owner's.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional

from openprogram.state.store.project.kept_document import KeptDocument

_log = logging.getLogger(__name__)

FILE = "folder-trust.json"
#: Announced when an answer or a noted file changes what is asked.
TOPIC = "folder_trust"
ENVIRONMENT = "OPENPROGRAM_TRUST_FOLDERS"
STATES = ("ask", "all", "off")
MAX_FOLDERS = 1500
MAX_FILES = 200
#: A longer file is not held in memory as a whole.
MAX_BYTES = 4 * 1024 * 1024
#: A longer one is known by its size and time instead of its text.
MAX_HASHED = 64 * 1024 * 1024
#: How many texts of one file stay agreed to.
MAX_TEXTS = 12
#: What the review shows of one file.
MAX_SHOWN = 20_000
_SKIPPED = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "out", "target", "vendor", ".next",
    ".tox", ".cache", "site-packages", ".mypy_cache", ".pytest_cache",
})
INSTRUCTIONS = ("AGENTS.md", "CLAUDE.md")
#: Read by OpenProgram in the project's folder: ``(folder or file, suffix, kind, also below)``.
OWN_PLACES: tuple[tuple[str, str, str, bool], ...] = (
    (".openprogram/commands", ".md", "command", True),
    (".claude/agents", ".md", "agent", False),
    (".agents/agents", ".md", "agent", False),
    (".openprogram/plugins.json", "", "plugins", False),
    ("skills", "SKILL.md", "skill", True),
    # What other agents run in a new worktree; offered as the command that prepares one (``host.project_commands``).
    (".cursor/worktrees.json", "", "setup", False), ("conductor.json", "", "setup", False),
    (".codex/environments", ".toml", "setup", False),
)
_CLAUDE = (
    (".claude/settings.json", "", "settings", False), (".claude/settings.local.json", "", "settings", False),
    (".mcp.json", "", "servers", False), (".claude/CLAUDE.md", "", "instructions", False),
    ("CLAUDE.md", "", "instructions", False), ("CLAUDE.local.md", "", "instructions", False),
    (".claude/rules", ".md", "instructions", True), (".claude/commands", ".md", "command", True),
    (".claude/skills", "SKILL.md", "skill", True), (".claude/output-styles", ".md", "instructions", True),
)
_CODEX = (
    (".codex/config.toml", "", "settings", False), (".codex/hooks.json", "", "settings", False),
    (".codex/rules", ".rules", "settings", False), ("AGENTS.override.md", "", "instructions", False),
    (".agents/skills", "SKILL.md", "skill", True), (".codex/skills", "SKILL.md", "skill", True),
    (".codex/agents", ".toml", "agent", True),
)
_CURSOR = (
    (".cursor/cli.json", "", "settings", False), (".cursor/hooks.json", "", "settings", False),
    (".cursor/mcp.json", "", "servers", False), (".cursor/rules", ".mdc", "instructions", True),
    (".cursorrules", "", "instructions", False), (".cursor/commands", ".md", "command", True),
    (".cursor/agents", ".md", "agent", True), (".cursor/skills", "SKILL.md", "skill", True),
    (".agents/skills", "SKILL.md", "skill", True),
)
_GEMINI = (
    (".gemini/settings.json", "", "settings", False), (".gemini/commands", ".toml", "command", True),
    (".gemini/skills", "SKILL.md", "skill", True), ("GEMINI.md", "", "instructions", False),
    (".gemini/GEMINI.md", "", "instructions", False), (".gemini/agents", ".md", "agent", True),
    (".gemini/extensions", "gemini-extension.json", "plugins", True), (".gemini/policies", ".toml", "settings", True),
    (".agents/skills", "SKILL.md", "skill", True),
)
_OPENCODE = (
    ("opencode.json", "", "settings", False), ("opencode.jsonc", "", "settings", False),
    (".opencode/opencode.json", "", "settings", False), (".opencode/opencode.jsonc", "", "settings", False),
    (".opencode/package.json", "", "plugins", False), (".agents/skills", "SKILL.md", "skill", True),
    (".opencode", ".md", "command", True), (".opencode", ".ts", "plugins", True), (".opencode", ".js", "plugins", True),
)
#: What an outside agent reads there by itself, by the harness's provider. Another agent is taken to read
#: the files several of them share.
ENGINE_PLACES: dict[str, tuple[tuple[str, str, str, bool], ...]] = {
    "claude-code-harness": _CLAUDE, "codex-harness": _CODEX, "cursor-harness": _CURSOR,
    "gemini-cli-harness": _GEMINI, "antigravity-harness": _GEMINI, "opencode-harness": (*_OPENCODE, *_CLAUDE),
}
_SHARED_PLACES = ((".mcp.json", "", "servers", False), (".agents/skills", "SKILL.md", "skill", True))


@dataclass(frozen=True)
class SteeringFile:
    """One file that takes effect by being there."""

    #: The path below the folder of the record, with forward slashes.
    path: str
    kind: str
    sha256: str
    text: str
    size: int
    #: Agreed to earlier with another text.
    changed: bool = False

    def public(self, *, whole: bool = False) -> dict[str, Any]:
        """The file for the review: the beginning of its text, or with ``whole`` all of it that was read."""
        shown = self.text if whole else self.text[:MAX_SHOWN]
        text = visible(shown)
        return {"path": self.path, "kind": self.kind, "sha256": self.sha256, "size": self.size, "text": text,
                "cut": len(self.text) > len(shown) or self.size > MAX_BYTES, "changed": self.changed,
                "marked": text != shown}


@dataclass(frozen=True)
class Review:
    """What a folder brings, and what the person said about it."""

    folder: str
    state: str
    by: str
    #: Files that stay off until the person agrees; empty in a folder set to ``all`` or ``off``.
    pending: tuple[SteeringFile, ...] = ()
    #: The files agreed to, by path.
    agreed: tuple[str, ...] = ()
    #: Files the person left out when they agreed to others.
    declined: tuple[SteeringFile, ...] = ()

    def public(self) -> dict[str, Any]:
        return {"folder": self.folder, "state": self.state, "by": self.by,
                "pending": [item.public() for item in self.pending], "agreed": list(self.agreed),
                "declined": [item.path for item in self.declined]}


#: Characters that a page does not show, or that change the order in which others are shown.
_NOT_SHOWN = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u061c\u115f\u1160\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164"
    "\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb\U0001d173-\U0001d17a\U000e0000-\U000e0fff]")
_JOINERS = "\u200c\u200d"


def visible(text: str) -> str:
    """``text`` with every character that a page does not show written as its number: instructions can be
    hidden in such characters, which the agent reads all the same."""
    def written(found: re.Match[str]) -> str:
        char, at = found[0], found.start()
        before, after = text[at - 1:at] if at else "", text[at + 1:at + 2]
        usual = (after == "\n" if char == "\r" else at == 0 if char == "\ufeff" else
                 # Joins letters or picks the drawing of a sign: usual after one that is not ASCII, as in emoji,
                 # and in the keycap signs.
                 after == "\u20e3" or not before.isascii() and not _NOT_SHOWN.match(before)
                 or before == "\ufe0f" and char == "\u200d"
                 if char in _JOINERS or "\ufe00" <= char <= "\ufe0f" else False)
        return char if usual else f"[U+{ord(char):04X}]"

    return _NOT_SHOWN.sub(written, text)


# places

def _resolved(path: str | os.PathLike) -> Path:
    return Path(path).expanduser().resolve()


def _key(path: Path) -> str:
    return os.path.normcase(str(path))


def _home() -> Path:
    return Path.home().resolve()


def _git_root(folder: Path) -> Optional[Path]:
    """The top of the checkout ``folder`` is in. One at the home folder or above it holds everything
    the person has, so it is no project."""
    home = _home()
    for place in (folder, *folder.parents):
        if place == home or place in home.parents:
            return None
        if (place / ".git").exists():
            return place
    return None


def _on_a_share(named: str, root: Path) -> bool:
    """Whether a file of a local folder names a path on another computer. Windows signs in there as soon as the
    path is looked at, which a strange file does not decide."""
    return named.replace("/", "\\").startswith("\\\\") and not str(root).startswith("\\\\")


def _main_checkout(root: Path) -> Optional[Path]:
    """The main checkout of the linked worktree at ``root``; both sides have to name each other, as
    any folder can hold a ``.git`` file that points somewhere."""
    link = root / ".git"
    try:
        if not link.is_file():
            return None
        named = link.read_text(encoding="utf-8", errors="replace").strip()
        if not named.startswith("gitdir:"):
            return None
        named = named.removeprefix("gitdir:").strip()
        if _on_a_share(named, root):
            return None
        kept = (root / named).resolve()
        if kept.parent.name != "worktrees" or kept.parent.parent.name != ".git":
            return None
        named = (kept / "gitdir").read_text(encoding="utf-8", errors="replace").strip()
        if _on_a_share(named, root):
            return None
        back = Path(named)
        if not back.is_absolute():
            back = kept / back
        if _key(back.resolve()) != _key(link.resolve()):
            return None
        return kept.parent.parent.parent
    except OSError:
        return None


def main_place(path: Path) -> Path:
    """``path``, in the main checkout when it is in a linked worktree."""
    root = _git_root(path)
    main = _main_checkout(root) if root is not None else None
    return main / path.relative_to(root) if main is not None and root is not None else path


def root_of(folder: str | os.PathLike) -> Path:
    """The folder an answer about ``folder`` is kept for."""
    place = _resolved(folder)
    root = _git_root(place)
    if root is None:
        return place
    return _main_checkout(root) or root


# the file

_document = KeptDocument(FILE, "folders")


def _load() -> dict[str, Any]:
    """The kept answers; the shared object, not to be changed. A file that is lost names no folder: each is
    asked about again."""
    return _document.read(_begin)


def _begin() -> dict[str, Any]:
    """The first file: the projects there are were used before the question existed."""
    from openprogram.state.paths import configured_workdir
    from openprogram.state.store.project import registry

    with _document.changing() as (document, there):
        if not there:
            used = [row["path"] for row in registry.rows().values()
                    if row.get("path") and not row.get("is_default") and (row.get("machine_id") or "local") == "local"]
            for folder in (*used, configured_workdir()):
                try:
                    root = root_of(folder) if folder else None
                except OSError:
                    continue
                if root is not None and root != _home():
                    document["folders"][_key(root)] = {
                        "path": str(root), "state": "all", "by": "update", "files": {}, "at": time.time()}
    return document


def _announce() -> None:
    from openprogram.host._platform import changes

    changes.publish(TOPIC)
    changes.signal(TOPIC)


def _all_are_the_owners() -> bool:
    return os.environ.get(ENVIRONMENT, "").strip().lower() in ("1", "true", "yes", "on")


def asks() -> bool:
    """Whether new folders are asked about at all."""
    if _all_are_the_owners():
        return False
    from openprogram.state.standalone import is_standalone_run

    if is_standalone_run():
        # A script reads the folder its own author works in.
        return False
    from openprogram.state.user.config import read_config_value

    tools = read_config_value("tools")
    return not (isinstance(tools, dict) and tools.get("review_new_folders") is False)


# answers

def _record(place: Path) -> tuple[Optional[Path], Optional[dict[str, Any]]]:
    """The nearest record at ``place`` or above it, with its folder."""
    folders = _load()["folders"]
    if folders:
        for folder in (place, *place.parents):
            found = folders.get(_key(folder))
            if isinstance(found, dict):
                return folder, found
    return None, None


def opened(folder: str | os.PathLike) -> None:
    """A project was made of ``folder``: what it brings is asked about, unless there is an answer."""
    if _all_are_the_owners():
        return
    try:
        root = root_of(folder)
        above, record = _record(root)
        if record is not None and (_key(above) == _key(root) or
                                   record.get("state") == "all" and record.get("by") == "person"):
            return
        with _document.changing() as (document, _there):
            document["folders"].setdefault(_key(root), {
                "path": str(root), "state": "ask", "by": "", "files": {}, "at": time.time()})
    except OSError:
        # Without a record of its own the folder is asked about too, unless one above it was agreed to.
        _log.warning("no trust record for %s", folder, exc_info=True)


def begin() -> None:
    """Make the file while the projects in the registry are the ones from before. Called before a new one is added."""
    if not _all_are_the_owners():
        try:
            _load()
        except OSError:
            _log.warning("the trust records could not be made", exc_info=True)


def moved(old: str | os.PathLike, new: str | os.PathLike) -> None:
    """A project's folder is at another place now; its answer goes with it."""
    if _all_are_the_owners():
        return
    try:
        was = _load()["folders"].get(_key(Path(old).expanduser().absolute()))
        if not isinstance(was, dict):
            return
        root = root_of(new)
        with _document.changing() as (document, _there):
            # The same files with the same text; anything else asks as before.
            document["folders"].setdefault(_key(root), {**was, "path": str(root)})
            document["folders"].pop(_key(Path(old).expanduser().absolute()), None)
    except OSError:
        _log.warning("trust record of %s not moved to %s", old, new, exc_info=True)


def _texts(record: Optional[Mapping[str, Any]], table: str = "files") -> dict[str, tuple[str, ...]]:
    """The texts agreed to of each file, or left out (``declined``), by their SHA-256."""
    files = (record or {}).get(table)
    return {str(name): tuple(map(str, shas)) for name, shas in files.items() if isinstance(shas, list)} \
        if isinstance(files, dict) else {}


def _without_text(record: dict[str, Any], relative: str, sha: str, table: str) -> None:
    files = record.get(table)
    if isinstance(files, dict) and isinstance(files.get(relative), list):
        files[relative] = [item for item in files[relative] if item != sha]
        if not files[relative]:
            del files[relative]


def _with_text(record: dict[str, Any], relative: str, sha: str, table: str = "files") -> None:
    """``sha`` is agreed to, or left out, and no longer the other one."""
    _without_text(record, relative, sha, "declined" if table == "files" else "files")
    files = record.setdefault(table, {})
    kept = files.get(relative)
    files[relative] = [*(item for item in kept if item != sha), sha][-MAX_TEXTS:] if isinstance(kept, list) else [sha]


def digest(data: bytes) -> str:
    """The SHA-256 of a text. Line ends do not count: Git writes them differently in two checkouts of one text."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


@dataclass(frozen=True)
class _Text:
    sha256: str
    #: The bytes, of a file longer than :data:`MAX_BYTES` the beginning.
    data: bytes
    size: int

    @property
    def empty(self) -> bool:
        return not self.data.strip() and len(self.data) == self.size


def _read(path: Path) -> Optional[_Text]:
    """The file at ``path``; ``None`` when there is none. One of any length is found: its reader has no limit."""
    try:
        if not path.is_file():
            return None
        info = path.stat()
        if info.st_size <= MAX_BYTES:
            data = path.read_bytes()
            return _Text(digest(data), data, len(data))
        found, held = hashlib.sha256(), b""
        with path.open("rb") as file:
            head = file.read(MAX_SHOWN * 4)
            if info.st_size > MAX_HASHED:
                return _Text(digest(f"{info.st_size} {info.st_mtime_ns}".encode()), head, info.st_size)
            part = head
            while part:
                part = held + part
                # The two bytes of a line end can lie in two parts.
                held = b"\r" if part.endswith(b"\r") else b""
                found.update(part[:len(part) - len(held)].replace(b"\r\n", b"\n"))
                part = file.read(1 << 20)
        found.update(held)
        return _Text(found.hexdigest(), head, info.st_size)
    except OSError:
        return None


def allows(path: str | os.PathLike, *, note: bool = False) -> bool:
    """Whether the file at ``path`` may take effect. With ``note`` one that may not is listed in the
    review of its folder, also where a look through the folder would not find it."""
    if not asks():
        return True
    at = Path(path).expanduser().absolute()
    parent = at.parent.resolve()
    if parent == _home():
        return True
    # The name as it is in the folder, whatever a link of that name leads to.
    place = main_place(parent) / at.name
    folder, record = _record(place.parent)
    if record is not None and record.get("state") == "all":
        return True
    if folder is None:
        folder = root_of(parent)
    relative = place.relative_to(folder).as_posix() if place.is_relative_to(folder) else place.name
    agreed = _texts(record)
    if relative in agreed:
        there = _read(at)
        if there is not None and there.sha256 in agreed[relative]:
            return True
    if note and (record or {}).get("state") != "off":
        _note(folder, relative)
    return False


def _note(folder: Path, relative: str) -> None:
    known = _load()["folders"].get(_key(folder)) or {}
    if relative in (known.get("noted") or ()):
        return
    try:
        with _document.changing() as (document, _there):
            record = document["folders"].setdefault(_key(folder), {
                "path": str(folder), "state": "ask", "by": "", "files": {}, "at": time.time()})
            noted = [item for item in record.get("noted") or () if item != relative]
            record["noted"] = [*noted, relative][-MAX_FILES:]
        _announce()
    except OSError:
        _log.warning("%s in %s not noted", relative, folder, exc_info=True)


def checkout_of(folder: str | os.PathLike) -> Optional[Path]:
    """The top of the checkout ``folder`` is in; ``None`` outside of one, and for one that holds the home folder."""
    return _git_root(_resolved(folder))


def uses_every_file(folder: str | os.PathLike) -> bool:
    """Whether every file of the folder takes effect, for whatever reason."""
    return not asks() or (_record(root_of(folder))[1] or {}).get("state") == "all"


def used_before(folder: str | os.PathLike) -> bool:
    """Whether the folder was a project before this question existed."""
    if _all_are_the_owners():
        return True
    _at, record = _record(root_of(folder))
    return record is not None and record.get("by") == "update"


def trusted_by_person(folder: str | os.PathLike) -> bool:
    """Whether the person agreed to every file of this folder, also later ones."""
    _at, record = _record(root_of(folder))
    return record is not None and record.get("state") == "all" and record.get("by") == "person"


# what is there

def _named(name: str, suffix: str) -> bool:
    """Whether ``name`` has ``suffix``, or is it when it is no ending. In any case: two systems open a file by
    a name written otherwise."""
    name, suffix = name.lower(), suffix.lower()
    return name.endswith(suffix) if suffix.startswith(".") else name == suffix


def _below(top: Path, folder: Path, suffix: str, deep: bool) -> Iterator[Path]:
    """The files of ``folder``, all of them: a reader has no limit either. A link is followed while it stays
    in ``top``; what it leads to elsewhere did not come with the folder."""
    if not folder.is_dir():
        return
    inside = {_key(folder.resolve()), _key(top.resolve())}
    seen: set[str] = set()
    for here, below, names in os.walk(folder, followlinks=True):
        real = _key(Path(here).resolve())
        if real in seen or not any(real == place or real.startswith(place.rstrip(os.sep) + os.sep) for place in inside):
            below[:] = []
            continue
        seen.add(real)
        below[:] = sorted(name for name in below if name not in (".git", "node_modules")) if deep else []
        for name in sorted(names):
            if _named(name, suffix):
                yield Path(here) / name


def _in_places(folder: Path, places: Iterable[tuple[str, str, str, bool]]) -> Iterator[tuple[Path, str]]:
    for place, suffix, kind, deep in places:
        if suffix:
            for path in _below(folder, folder / place, suffix, deep):
                yield path, kind
        elif (folder / place).is_file():
            yield folder / place, kind


def _instructions(folder: Path) -> Iterator[Path]:
    """The instruction files below ``folder``, the nearest first, as far as :data:`MAX_FOLDERS` reaches."""
    queue, looked = [folder], 0
    while queue and looked < MAX_FOLDERS:
        here = queue.pop(0)
        looked += 1
        names: set[str] = set()
        below = []
        try:
            with os.scandir(here) as entries:
                for entry in entries:
                    if entry.name in INSTRUCTIONS:
                        names.add(entry.name)
                    elif entry.name not in _SKIPPED and not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False):
                        below.append(here / entry.name)
        except OSError:
            continue
        if names:
            # Without an AGENTS.md beside it a CLAUDE.md is read as one.
            yield here / (INSTRUCTIONS[0] if INSTRUCTIONS[0] in names else INSTRUCTIONS[1])
        queue += sorted(below)


def engine_places(engine: str) -> tuple[tuple[str, str, str, bool], ...]:
    """What the agent of the harness ``engine`` reads in a folder by itself; empty for OpenProgram's own loop."""
    return ENGINE_PLACES.get(engine, _SHARED_PLACES) if engine else ()


def _found(folder: Path, engine: str) -> Iterator[tuple[Path, str]]:
    top = _git_root(folder) or folder
    above = [place for place in folder.parents if place == top or top in place.parents]
    for place in reversed(above):
        for name in INSTRUCTIONS:
            if (place / name).is_file():
                yield place / name, "instructions"
                break
        yield from _in_places(place, OWN_PLACES[1:3])
        yield from _in_places(place, engine_places(engine))
    for path in _instructions(folder):
        yield path, "instructions"
    yield from _in_places(folder, (*OWN_PLACES, *engine_places(engine)))


def review(folder: str | os.PathLike, engine: str = "", extra: Iterable[Path] = ()) -> Review:
    """What is in ``folder`` that takes effect by itself, and what the person said about it.

    ``engine`` is the harness provider that runs the conversation, whose own files count then. ``extra``
    are files somebody chose from the folder. A folder with an answer for all of it is not looked through.
    At most :data:`MAX_FILES` files are asked about at once; the next review has the others.
    """
    here = _resolved(folder)
    root = root_of(here)
    if not asks() or here == _home():
        return Review(str(root), "all", "setting" if here != _home() else "person")
    at, record = _record(root)
    state = str((record or {}).get("state") or "ask")
    agreed, left_out = _texts(record), _texts(record, "declined")
    if state != "ask":
        return Review(str(at or root), state, str((record or {}).get("by") or ""), agreed=tuple(sorted(agreed)))
    base = at if at is not None else root
    top = _git_root(here) or here
    # Noted below the folder of the record, which is the main checkout's when this is a worktree.
    noted = [top / place.relative_to(root) if place.is_relative_to(root) else place
             for place in (base / item for item in (record or {}).get("noted") or ())]
    pending: dict[str, SteeringFile] = {}
    declined: dict[str, SteeringFile] = {}
    for path, kind in (*_found(here, engine), *((path, "instructions") for path in (*noted, *extra))):
        place = main_place(path.parent) / path.name
        if not place.is_relative_to(base):
            continue
        relative = place.relative_to(base).as_posix()
        if relative in pending or relative in declined or len(pending) >= MAX_FILES:
            continue
        there = _read(path)
        if there is None or there.empty or there.sha256 in agreed.get(relative, ()):
            continue
        table = declined if there.sha256 in left_out.get(relative, ()) else pending
        table[relative] = SteeringFile(relative, kind, there.sha256, there.data.decode("utf-8", errors="replace"),
                                       there.size, relative in agreed)
    return Review(str(base), state, str((record or {}).get("by") or ""), tuple(pending.values()),
                  tuple(sorted(name for name in agreed if name not in pending and name not in declined)),
                  tuple(declined.values()))


def decide(folder: str | os.PathLike, answer: str, files: Mapping[str, str] | None = None,
           declined: Mapping[str, str] | None = None) -> None:
    """Keep the person's answer about ``folder``.

    ``files``: agree to these files, ``{path: sha256}`` as the review gave them, and leave those of
    ``declined`` out without asking again. A file that is another one by now is not what was agreed to,
    and keeps asking. ``always``: every file, also later ones.
    ``off``: none. ``reset``: forget what was agreed to, so all of them ask again.
    """
    if answer not in ("files", "always", "off", "reset"):
        raise ValueError(f"unknown answer: {answer}")
    here = _resolved(folder)
    root = root_of(here)
    if here == _home():
        raise ValueError("the files of the home folder are the person's own")
    at, _record_there = _record(root)
    # An answer to a folder inside one that was agreed to as a whole is about this folder.
    base = root if at is None or answer != "files" else at
    with _document.changing() as (document, _there):
        record = document["folders"].setdefault(_key(base), {"path": str(base), "files": {}})
        if answer == "files":
            for name, sha in (files or {}).items():
                _with_text(record, str(name), str(sha))
            for name, sha in (declined or {}).items():
                _with_text(record, str(name), str(sha), "declined")
        elif answer != "always":
            record["files"] = {}
        record.update(state={"always": "all", "off": "off"}.get(answer, "ask"), by="person", at=time.time())
        if answer != "files":
            record.pop("noted", None)
            record.pop("declined", None)
    _announce()


def agree_to(path: str | os.PathLike) -> None:
    """The person chose this file by name, which is the answer about it."""
    if _all_are_the_owners():
        return
    at = Path(path).expanduser().absolute()
    there = _read(at)
    if there is None or allows(at):
        return
    place = main_place(at.parent.resolve()) / at.name
    folder, _record_there = _record(place.parent)
    folder = folder or root_of(at.parent)
    with _document.changing() as (document, _there):
        record = document["folders"].setdefault(_key(folder), {
            "path": str(folder), "state": "ask", "by": "", "files": {}, "at": time.time()})
        _with_text(record, place.relative_to(folder).as_posix(), there.sha256)
    _announce()


def _recorded(path: str | os.PathLike) -> tuple[Path, str, Optional[dict[str, Any]], Optional[_Text]]:
    """The folder that decides about the file, its path below it, the record there, and its text now."""
    at = Path(path).expanduser().absolute()
    parent = at.parent.resolve()
    place = main_place(parent) / at.name
    folder, record = _record(place.parent)
    folder = folder or root_of(parent)
    relative = place.relative_to(folder).as_posix() if place.is_relative_to(folder) else place.name
    return folder, relative, record, _read(at)


def agreed_to(path: str | os.PathLike) -> bool:
    """Whether the person agreed to this text of the file by its name, or to every file of its folder. Unlike
    :func:`allows` this does not hold for a folder that was in use before the question existed."""
    _folder, relative, record, there = _recorded(path)
    if (record or {}).get("state") == "all":
        return (record or {}).get("by") == "person"
    return there is not None and there.sha256 in _texts(record).get(relative, ())


def take_back(path: str | os.PathLike) -> None:
    """The person does not agree to this text of the file any more; it stays off without a question."""
    folder, relative, record, there = _recorded(path)
    if there is None or there.sha256 not in _texts(record).get(relative, ()):
        return
    with _document.changing() as (document, _there):
        kept = document["folders"].get(_key(folder))
        if isinstance(kept, dict):
            _with_text(kept, relative, there.sha256, "declined")
    _announce()


def waits(path: str | os.PathLike) -> bool:
    """Whether the person is still to be asked about the file: it is off, and they did not say so."""
    _folder, relative, record, there = _recorded(path)
    return there is not None and not there.empty and (record or {}).get("state") not in ("all", "off") and \
        there.sha256 not in {*_texts(record).get(relative, ()), *_texts(record, "declined").get(relative, ())}


def _takes_effect(path: Path) -> bool:
    """Whether a file of this name in this place is one of those a review lists."""
    if path.name in INSTRUCTIONS:
        return True
    where = path.as_posix()
    places = {place for some in (OWN_PLACES, _SHARED_PLACES, *ENGINE_PLACES.values()) for place in some}
    return any(f"/{place}/" in where and _named(path.name, suffix) if suffix else where.endswith(f"/{place}")
               for place, suffix, _kind, _deep in places)


@contextmanager
def edited_by_person(path: str | os.PathLike) -> Iterator[None]:
    """The person saves this file in OpenProgram's own editor during the block.

    A file that took effect still does with the new text, and a new one is their own. One they have not
    agreed to stays off: a change to a part is not the answer about the rest.
    """
    at = Path(path)
    there = _read(at)
    theirs = _takes_effect(at) and (there is None or there.empty or allows(at))
    yield
    if theirs:
        agree_to(at)


def _read_by_an_engine(item: SteeringFile) -> bool:
    """Files only OpenProgram reads, or offers, do not keep an outside agent from starting."""
    if item.kind == "skill" and not any(part.startswith(".") for part in item.path.split("/")):
        return False    # ``skills/`` of the project
    return item.kind != "setup" and "/.openprogram/" not in f"/{item.path}"


def pending_for_engine(folder: str | os.PathLike, engine: str) -> list[SteeringFile]:
    """The files the harness ``engine`` would read in ``folder`` and the person has not agreed to."""
    found = review(folder, engine)
    if found.state != "off":
        return [item for item in (*found.pending, *found.declined) if _read_by_an_engine(item)]
    # Kept off without a question: look at what the agent would read all the same.
    here = _resolved(folder)
    rows: dict[str, SteeringFile] = {}
    for path, kind in _found(here, engine):
        there = _read(path)
        if there is not None and not there.empty:
            name = path.name if not path.is_relative_to(here) else path.relative_to(here).as_posix()
            rows[name] = SteeringFile(name, kind, there.sha256, "", there.size)
    return [item for item in rows.values() if _read_by_an_engine(item)]


__all__ = [
    "ENVIRONMENT", "INSTRUCTIONS", "MAX_SHOWN", "OWN_PLACES", "Review", "STATES", "SteeringFile", "TOPIC", "agree_to",
    "agreed_to", "allows", "asks", "begin", "checkout_of", "decide", "digest", "engine_places", "main_place", "moved",
    "opened", "pending_for_engine", "review", "root_of", "take_back", "trusted_by_person", "used_before",
    "uses_every_file", "visible", "waits",
]
