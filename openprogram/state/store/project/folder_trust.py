"""Which files of a folder may run something or give the agent instructions.

A folder can bring files that take effect without the person: ``AGENTS.md``
and ``CLAUDE.md``, slash commands, agents, plugin pins, and the settings,
hooks and MCP servers an outside agent (Claude Code, Codex, ...) reads there.
Folder review is opt-in via ``tools.review_new_folders`` (default off). When
enabled, those files stay off in a folder opened for the first time until the
person has seen them and agreed. The answer is kept per folder in
``<state>/folder-trust.json``::

    {"version": 1, "folders": {"<folder>": {
        "path": "...", "state": "ask" | "all" | "off", "by": "person" | "update",
        "files": {"AGENTS.md": ["<sha256>"]}, "declined": {"b.md": ["<sha256>"]},
        "noted": ["sub/AGENTS.md"], "forgotten": 1.0, "at": 1.0}}}

``ask``: a file takes effect once the person has agreed to exactly this text,
so a changed or a new one asks again; the last texts agreed to stay agreed,
as two branches may hold different ones. A text the person left out (``declined``)
stays off without another question. ``all``: every file, also later ones.
``off``: none, and no question. The folders of the projects that exist when the
file is first made are ``all`` with ``by: update``: they were used before this
question existed.

A script that such a file names (``named_files``) is asked about in the same way:
the file takes effect while the person has agreed to the script as it is.

OpenProgram's own hooks (``.openprogram/hooks.json``) run programs by
themselves and wait for the person also while folder review is off: the review
then has that file alone, with the scripts it names, and ``by`` is ``setting``.

Skills, slash commands and agents are in the review, and whether one counts is
decided in ``state.safeguards.project_files``. When folder review is off they
take effect without pins; when enabled they wait for an answer of the person
alone (``by: update`` is none). A pin made there before ``forgotten``, the last
answer ``off`` or ``reset``, does not count.

The folder of a record is the top of the git checkout, or the project's folder
outside git. A linked worktree counts as its main checkout. A folder without a
record of its own goes by the nearest one above it. Files of the home folder
itself are the person's own. A folder on another machine, where an outside
agent works, has the key ``<machine id>:<folder>`` and in ``computer`` a mark of
the connection: another computer under the same name is asked about anew. Its
files are read by ``host.machines.folder_trust``.

``tools.review_new_folders=True`` turns the review on; ``OPENPROGRAM_TRUST_FOLDERS=1``
turns it off regardless of the setting, for a computer where every folder is the owner's.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from openprogram.state.store.project import folder_look, named_files
from openprogram.state.store.project.kept_document import KeptDocument
from openprogram.state.store.project.steering_places import (
    HOOKS, INSTALLED, INSTRUCTIONS, OWN_PLACES, engine_below, engine_places, holding_folder, named, only_ours,
    own_kind, takes_effect,
)

_log = logging.getLogger(__name__)

FILE = "folder-trust.json"
#: Announced when an answer or a noted file changes what is asked.
TOPIC = "folder_trust"
ENVIRONMENT = "OPENPROGRAM_TRUST_FOLDERS"
STATES = ("ask", "all", "off")
MAX_FILES = 200
#: A longer file is not held in memory as a whole.
MAX_BYTES = 4 * 1024 * 1024
#: A longer one is known by its size and time instead of its text.
MAX_HASHED = 64 * 1024 * 1024
#: How many texts of one file stay agreed to.
MAX_TEXTS = 12
#: What the review shows of one file.
MAX_SHOWN = 20_000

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
    #: The files that name this one; for a script or an imported text the only reason it is here.
    named_by: tuple[str, ...] = ()
    #: Whether it takes effect by being there, too.
    own: bool = True

    def public(self, *, whole: bool = False) -> dict[str, Any]:
        """The file for the review: the beginning of its text, or with ``whole`` all of it that was read."""
        shown = self.text if whole else self.text[:MAX_SHOWN]
        text = visible(shown)
        return {"path": self.path, "kind": self.kind, "sha256": self.sha256, "size": self.size, "text": text,
                "cut": len(self.text) > len(shown) or self.size > MAX_BYTES, "changed": self.changed,
                "marked": text != shown, "named_by": list(self.named_by)}

    @property
    def readers(self) -> tuple[str, ...]:
        """The files by which it takes effect."""
        return (self.path, *self.named_by) if self.own else self.named_by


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
    #: The outside agent whose files were looked for too.
    engine: str = ""
    #: The folder is too large to be looked through completely: the agent may meet a file that is not here.
    partial: bool = False
    #: Patterns of the instruction files that Claude Code is told to leave out (``folder_look.left_out``).
    leave_out: tuple[str, ...] = ()
    #: The name of the machine the folder is on; ``""`` for this computer.
    computer: str = ""
    #: The folder the agent works in, below ``folder``.
    here: str = ""

    def public(self) -> dict[str, Any]:
        return {"folder": self.folder, "state": self.state, "by": self.by,
                "pending": [item.public() for item in self.pending], "agreed": list(self.agreed),
                "declined": [item.path for item in self.declined], "computer": self.computer, "partial": self.partial,
                "engine": self.engine,
                # Whether the outside agent answers here before the person did.
                "starts": not self.stops_engine()}

    def for_engine(self) -> list[SteeringFile]:
        """The files the outside agent would read and the person has not agreed to."""
        return [item for item in (*self.pending, *self.declined)
                if not all(only_ours(reader) for reader in item.readers) and not self._below_codex(item)]

    def _below_codex(self, item: SteeringFile) -> bool:
        # Codex reads instructions from the top of the checkout down to its own folder.
        return self.engine == "codex-harness" and item.own and item.kind == "instructions" and not (
            f"{self.here}/".startswith(f"{item.path.rpartition('/')[0]}/") or "/" not in item.path)

    def stops_engine(self) -> list[SteeringFile]:
        """Those that keep it from starting: Claude Code can leave a folder's files out, Codex only its
        instructions, any other agent none of them."""
        if not self.engine or self.engine == "claude-code-harness":
            return []
        files = self.for_engine()
        if self.engine == "codex-harness":
            files = [item for item in files if any("/.codex/" in f"/{reader}" or reader.lower().endswith("/skill.md")
                                                   for reader in item.readers if not only_ours(reader))]
        return files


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
    except (OSError, ValueError, RuntimeError):  # no path, or links in a circle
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
            projects = [row for row in registry.rows().values() if row.get("path") and not row.get("is_default")]
            used = [row["path"] for row in projects if (row.get("machine_id") or "local") == "local"]
            for row in projects:
                if (machine := row.get("machine_id") or "local") != "local":
                    document["folders"][key_there(machine, row["path"])] = {
                        "path": row["path"], "state": "all", "by": "update", "files": {}, "at": time.time()}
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
    """Whether new folders are asked about at all (opt-in via ``tools.review_new_folders``)."""
    if _all_are_the_owners():
        return False
    from openprogram.state.standalone import is_standalone_run

    if is_standalone_run():
        # A script reads the folder its own author works in.
        return False
    from openprogram.state.user.config import read_config_value

    tools = read_config_value("tools")
    return isinstance(tools, dict) and tools.get("review_new_folders") is True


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
    if not asks():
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
    if asks():
        try:
            _load()
        except OSError:
            _log.warning("the trust records could not be made", exc_info=True)


def moved(old: str | os.PathLike, new: str | os.PathLike) -> None:
    """A project's folder is at another place now; its answer goes with it."""
    if _all_are_the_owners() or not asks() and not _document.path().exists():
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
class Text:
    sha256: str
    #: The bytes, of a file longer than :data:`MAX_BYTES` the beginning.
    data: bytes
    size: int

    @property
    def empty(self) -> bool:
        return not self.data.strip() and len(self.data) == self.size

    @property
    def words(self) -> str:
        return self.data.decode("utf-8", errors="replace")


def _read(path: Path, hashed: int = MAX_HASHED) -> Optional[Text]:
    """The file at ``path``; ``None`` when there is none. One of any length is found: its reader has no limit.
    One longer than ``hashed`` is known by its size and time."""
    try:
        if not path.is_file():
            return None
        info = path.stat()
        if info.st_size <= MAX_BYTES:
            data = path.read_bytes()
            return Text(digest(data), data, len(data))
        found, held = hashlib.sha256(), b""
        with path.open("rb") as file:
            head = file.read(MAX_SHOWN * 4)
            if info.st_size > hashed:
                return Text(digest(f"{info.st_size} {info.st_mtime_ns}".encode()), head, info.st_size)
            part = head
            while part:
                part = held + part
                # The two bytes of a line end can lie in two parts.
                held = b"\r" if part.endswith(b"\r") else b""
                found.update(part[:len(part) - len(held)].replace(b"\r\n", b"\n"))
                part = file.read(1 << 20)
        found.update(held)
        return Text(found.hexdigest(), head, info.st_size)
    except OSError:
        return None


def allows(path: str | os.PathLike, *, note: bool = False) -> bool:
    """Whether the file at ``path`` may take effect; for a skill, a command or an agent of OpenProgram
    ``project_files.refusal`` says it. With ``note`` one that may not is listed in the review of its
    folder, also where a look through the folder would not find it."""
    if not asks():
        return True
    at = Path(path).expanduser().absolute()
    parent = at.parent.resolve()
    if parent == _home():
        return True
    # The name as it is in the folder, whatever a link of that name leads to.
    folder, record = _record(main_place(parent))
    if record is not None and record.get("state") == "all":
        return True
    if folder is None:
        folder = root_of(parent)
    relative = _relative(at, folder)
    agreed = _texts(record)
    if relative in agreed:
        there = _read(at)
        if there is not None and there.sha256 in agreed[relative] and _scripts_agreed(at, folder, record, there):
            return True
    if note and (record or {}).get("state") != "off":
        _note(folder, relative)
    return False


def _relative(at: Path, folder: Path) -> str:
    """The path of the file ``at`` below the folder of a record, in the main checkout when it is in a worktree."""
    place = main_place(at.parent.resolve()) / at.name
    return place.relative_to(folder).as_posix() if place.is_relative_to(folder) else place.name


def _below_top(path: Path, top: Path) -> str:
    """The path of a folder below ``top``, ``""`` for ``top`` itself."""
    return path.relative_to(top).as_posix() if path != top and path.is_relative_to(top) else ""


def _named_by(at: Path, there: Text, kind: str, top: Path, here: Optional[Path] = None,
              imports: bool = False) -> Iterator[tuple[Path, bool]]:
    """``(file, whether it is read as instructions)`` for the files of ``top`` that the steering file ``at`` names."""
    if not at.is_relative_to(top):
        return
    root = top.resolve()
    if kind == "plugins" and own_kind(at.as_posix()) == "plugins":
        for path in _of_plugins(at, there):
            if path.resolve().is_relative_to(root):
                yield path, False
        return
    for found in named_files.find(at.relative_to(top).as_posix(), kind, there.words, top=str(top),
                                  here=_below_top(here or top, top), imports=imports):
        for name in found.paths:
            path = top / name
            try:
                # What a link leads to elsewhere did not come with the folder.
                if path.is_file() and path.resolve().is_relative_to(root):
                    yield path, found.text
            except OSError:
                continue


def _of_plugins(pin: Path, there: Text) -> Iterator[Path]:
    """The files of the plugins that ``plugins.json`` loads from the folder."""
    import json

    try:
        entries = json.loads(there.words)
    except ValueError:
        return
    entries = entries.get("plugins") if isinstance(entries, dict) else entries
    count = 0
    for entry in entries if isinstance(entries, list) else ():
        source = (entry.get("path") or entry.get("source")) if isinstance(entry, dict) else None
        if not isinstance(source, str) or _on_a_share(source, pin):
            continue
        for here, below, names in os.walk(pin.parent / source):
            below[:] = sorted(name for name in below if name != ".git" and name not in INSTALLED)
            for name in sorted(names):
                if name.lower().endswith((".py", ".js", ".mjs", ".ts", ".sh", ".json", ".toml", ".yaml", ".yml", ".md")):
                    yield Path(here) / name
                    count += 1
                    if count >= MAX_FILES // 2:
                        return


def _top_of(at: Path) -> Path:
    """The folder a steering file of OpenProgram belongs to: the checkout, or the one that holds its ``.claude``."""
    parent = at.parent.resolve()
    root = _git_root(parent)
    if root is not None:
        return root
    depth = len(parent.relative_to(parent.anchor).parts)
    held = holding_folder((parent / at.name).relative_to(parent.anchor).as_posix())
    return parent if not held else (parent, *parent.parents)[depth - len(held.split("/"))]


def _scripts(at: Path, folder: Path, there: Text) -> dict[str, str]:
    """``{path: sha256}`` of the files that OpenProgram's steering file ``at`` names, below the folder of the record."""
    kind = own_kind(at.as_posix())
    found: dict[str, str] = {}
    if kind:
        for path, _text in _named_by(at.parent.resolve() / at.name, there, kind, _top_of(at)):
            script = _read(path, MAX_BYTES)
            if script is not None and not script.empty:
                found[_relative(path, folder)] = script.sha256
    return found


def _scripts_agreed(at: Path, folder: Path, record: Optional[Mapping[str, Any]], there: Text) -> bool:
    agreed = _texts(record)
    return all(sha in agreed.get(name, ()) for name, sha in _scripts(at, folder, there).items())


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


def trusted_by_person(folder: str | os.PathLike) -> bool:
    """Whether the person agreed to every file of this folder, also later ones."""
    if not asks() and not _document.path().exists():
        return False
    _at, record = _record(root_of(folder))
    return record is not None and record.get("state") == "all" and record.get("by") == "person"


# what is there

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
            if named(name, suffix):
                yield Path(here) / name


def _in_places(folder: Path, places: Iterable[tuple[str, str, str, bool]]) -> Iterator[tuple[Path, str]]:
    for place, suffix, kind, deep in places:
        if suffix:
            for path in _below(folder, folder / place, suffix, deep):
                yield path, kind
        elif (folder / place).is_file():
            yield folder / place, kind


def _found(folder: Path, engine: str, look: folder_look.Look) -> Iterator[tuple[Path, str]]:
    top = _git_root(folder) or folder
    above = [place for place in folder.parents if place == top or top in place.parents]
    for place in reversed(above):
        for name in INSTRUCTIONS:
            if (place / name).is_file():
                yield place / name, "instructions"
                break
        yield from _in_places(place, OWN_PLACES[1:3])
        yield from _in_places(place, engine_places(engine))
    for path in look.instructions:
        yield path, "instructions"
    yield from _in_places(folder, (*OWN_PLACES, *engine_places(engine)))
    for place in look.configured:
        if place != folder:
            yield from _in_places(place, engine_below(engine).places)
    if engine != "claude-code-harness":    # which is told to leave them out
        for path in look.installed:
            yield path, "instructions"


#: A file that was found: its path below the folder of the record, its kind, its text, and where it is.
Row = tuple[str, str, Text, Any]


def sort_out(rows: Iterable[Row], names: Callable[[Row], Iterable[Row]], record: Optional[Mapping[str, Any]],
             ) -> tuple[list[SteeringFile], list[SteeringFile]]:
    """``(waiting, left out)`` of the files found, and of those they name (``names``), by the answers in ``record``."""
    agreed, declined = _texts(record), _texts(record, "declined")
    kept: dict[str, Optional[SteeringFile]] = {}
    waiting: dict[str, SteeringFile] = {}
    others: dict[str, SteeringFile] = {}

    def take(row: Row, by: str, depth: int) -> None:
        relative, kind, there, _at = row
        if relative in kept:
            known = kept[relative]
            if known is not None and by != relative:
                known = kept[relative] = replace(known, own=known.own or not by, named_by=tuple(dict.fromkeys(
                    (*known.named_by, *([by] if by else [])))))
                (waiting if relative in waiting else others)[relative] = known
            return
        if there.empty or len(waiting) >= MAX_FILES:
            return
        if there.sha256 in agreed.get(relative, ()):
            kept[relative] = None
        else:
            table = others if there.sha256 in declined.get(relative, ()) else waiting
            table[relative] = kept[relative] = SteeringFile(
                relative, kind, there.sha256, there.words, there.size, relative in agreed, (by,) if by else (), not by)
        if depth < named_files.IMPORT_DEPTH and kind != "script":
            for named_row in names(row):
                take(named_row, relative, depth + 1)

    for row in rows:
        take(row, "", 0)
    return list(waiting.values()), list(others.values())


def _row(path: Path, kind: str, base: Path, most: int = MAX_HASHED) -> Optional[Row]:
    """The file at ``path`` as the record of the folder ``base`` knows it, when it lies there."""
    place = main_place(path.parent) / path.name
    there = _read(path, most) if place.is_relative_to(base) else None
    return (place.relative_to(base).as_posix(), kind, there, path) if there is not None else None


def _review_of_hooks(here: Path, root: Path, engine: str) -> Review:
    """:func:`review` while new folders are not reviewed: every file is used but the project's hooks, which
    wait for the person (:func:`agreed_to`)."""
    from openprogram.state.standalone import is_standalone_run

    at, kind = main_place(here) / HOOKS, "settings"
    used = Review(str(root), "all", "setting", engine=engine)
    if _all_are_the_owners() or is_standalone_run() or not at.is_file():
        return used
    above, record = _record(root)
    base, state, by = above or root, str((record or {}).get("state") or "ask"), (record or {}).get("by")
    if state == "all" and by == "person":
        return replace(used, folder=str(base), by="person")
    there = _row(at, kind, base)
    if there is None or there[2].empty:
        return used

    def scripts(of: Row) -> Iterator[Row]:
        for path, _text in _named_by(of[3], of[2], of[1], _top_of(at)):
            if (found := _row(path, "script", base, MAX_BYTES)) is not None:
                yield found

    pending, declined = sort_out([there], scripts, record)
    asked = {item.path for item in (*pending, *declined)}
    agreed = tuple(sorted(name for name in {there[0], *(of[0] for of in scripts(there))} - asked))
    if state == "off":
        pending, declined, agreed = [], [*pending, *declined], ()
    return replace(used, folder=str(base), state="off" if state == "off" else "ask", pending=tuple(pending),
                   agreed=agreed, declined=tuple(declined))


def review(folder: str | os.PathLike, engine: str = "", extra: Iterable[Path] = ()) -> Review:
    """What is in ``folder`` that takes effect by itself, and what the person said about it.

    ``engine`` is the harness provider that runs the conversation, whose own files count then. ``extra``
    are files somebody chose from the folder. A folder with an answer for all of it is not looked through.
    At most :data:`MAX_FILES` files are asked about at once; the next review has the others.
    """
    here = _resolved(folder)
    root = root_of(here)
    if here == _home():
        return Review(str(root), "all", "person")
    if not asks():
        return _review_of_hooks(here, root, engine)
    at, record = _record(root)
    state = str((record or {}).get("state") or "ask")
    agreed = _texts(record)
    # Kept off without a question, an outside agent would read the files all the same: it is told which.
    if state == "all" or state == "off" and not engine:
        return Review(str(at or root), state, str((record or {}).get("by") or ""), agreed=tuple(sorted(agreed)),
                      engine=engine)
    base = at if at is not None else root
    top = _git_root(here) or here
    # Noted below the folder of the record, which is the main checkout's when this is a worktree.
    noted = [top / place.relative_to(root) if place.is_relative_to(root) else place
             for place in (base / item for item in (record or {}).get("noted") or ())]
    below = engine_below(engine)
    look = folder_look.look(here, below)

    def names(of: Row) -> Iterator[Row]:
        _relative_there, kind, there, path = of
        for named_file, text in _named_by(path, there, kind, top, here, imports=engine not in ("", "codex-harness")):
            if (found := _row(named_file, "instructions" if text else "script", base, MAX_BYTES)) is not None:
                yield found

    found = ((path, kind) for some in (_found(here, engine, look), ((path, "instructions") for path in (*noted, *extra)))
             for path, kind in some)
    pending, declined = sort_out((of for path, kind in found if (of := _row(path, kind, base)) is not None), names,
                                 record if state == "ask" else None)
    if state == "off":
        pending, declined = [], pending
    asked = {item.path for item in (*pending, *declined)}
    used = [path for path in (look.installed if any(INSTALLED.intersection(name.split("/")) for name in agreed) else ())
            if (of := _row(path, "instructions", base)) is not None and of[2].sha256 in agreed.get(of[0], ())]
    claude, place = engine == "claude-code-harness", main_place(here)
    found = Review(
        str(base), state, str((record or {}).get("by") or ""), tuple(pending),
        tuple(sorted(name for name in agreed if name not in asked)), tuple(declined), engine,
        partial=bool(below.names) and any(not claude or place.name not in INSTALLED for place in look.cut),
        here=_below_top(place, base))
    # While something waits, Claude Code starts without any file of the folder.
    return replace(found, leave_out=(folder_look.everything(top),) if found.for_engine() else
                   folder_look.left_out(look, here, used)) if claude else found


def decide(folder: str | os.PathLike, answer: str, files: Mapping[str, str] | None = None,
           declined: Mapping[str, str] | None = None) -> None:
    """Keep the person's answer about ``folder``.

    ``files``: agree to these files, ``{path: sha256}`` as the review gave them, and leave those of
    ``declined`` out without asking again. A file that is another one by now is not what was agreed to,
    and keeps asking. ``always``: every file, also later ones.
    ``off``: none. ``reset``: forget what was agreed to, so all of them ask again.
    """
    here = _resolved(folder)
    root = root_of(here)
    if here == _home():
        raise ValueError("the files of the home folder are the person's own")
    at, _record_there = _record(root)
    # An answer to a folder inside one that was agreed to as a whole is about this folder.
    base = root if at is None or answer != "files" else at
    keep_answer(_key(base), str(base), answer, files, declined)


def keep_answer(key: str, path: str, answer: str, files: Mapping[str, str] | None = None,
                declined: Mapping[str, str] | None = None, computer: str = "") -> None:
    """:func:`decide` for the record ``key`` of the folder ``path``; ``computer`` marks the connection of another machine."""
    if answer not in ("files", "always", "off", "reset"):
        raise ValueError(f"unknown answer: {answer}")
    with _document.changing() as (document, _there):
        record = document["folders"].get(key)
        if not isinstance(record, dict) or not _same_computer(record, computer):
            record = document["folders"][key] = {"path": path, "files": {}}
        if computer:
            record["computer"] = computer
        if answer == "files":
            for name, sha in (files or {}).items():
                _with_text(record, str(name), str(sha))
            for name, sha in (declined or {}).items():
                _with_text(record, str(name), str(sha), "declined")
        elif answer != "always":
            record["files"] = {}
            record["forgotten"] = time.time()
        if answer != "files" or record.get("state") != "all":  # where all are used, some agreed to change nothing else
            record.update(state={"always": "all", "off": "off"}.get(answer, "ask"), by="person", at=time.time())
        if answer != "files":
            record.pop("noted", None)
            record.pop("declined", None)
    _announce()


def _same_computer(record: Mapping[str, Any], computer: str) -> bool:
    # A record from before the question existed has no mark.
    return not record.get("computer") or record["computer"] == computer


def key_there(machine_id: str, folder: str) -> str:
    """The key of a folder on another machine."""
    return f"{machine_id}:{folder}"


def record_there(machine_id: str, folder: str, computer: str) -> tuple[str, Optional[dict[str, Any]]]:
    """The nearest record at ``folder`` on the machine or above it, with its folder."""
    from pathlib import PurePosixPath

    folders = _load()["folders"]
    at = PurePosixPath(folder)
    for place in (at, *at.parents):
        found = folders.get(key_there(machine_id, str(place)))
        if isinstance(found, dict) and _same_computer(found, computer):
            return str(place), found
    return "", None


def _is_text(there: Text, sha256: str) -> bool:
    """Whether the file holds the text of this ``text_sha256``. A skill's keeps its byte order mark."""
    from openprogram.state.files.text_encoding import text_of, text_sha256

    if there.size > len(there.data):
        return False
    texts = [text_of(there.data)]
    if there.data.startswith(b"\xef\xbb\xbf"):
        texts.append(f"\ufeff{texts[0]}")
    return sha256 in map(text_sha256, texts)


def _in_effect(at: Path) -> bool:
    """Whether the file counts by what the person said here."""
    return agreed_to(at) if own_kind(at.as_posix()) in ("skill", "command", "agent") else allows(at)


def agree_to(path: str | os.PathLike, shown: str = "") -> None:
    """The person chose this file by name, which is the answer about it. ``shown`` is the
    ``text_sha256`` of the text they read: a file that holds another one by now is not agreed to."""
    if _all_are_the_owners() or not shown and not asks():
        return
    at = Path(path).expanduser().absolute()
    there = _read(at)
    if there is None or shown and not _is_text(there, shown) or (agreed_to(at) if shown else _in_effect(at)):
        return
    place = main_place(at.parent.resolve()) / at.name
    folder, _record_there = _record(place.parent)
    folder = folder or root_of(at.parent)
    with _document.changing() as (document, _there):
        record = document["folders"].setdefault(_key(folder), {
            "path": str(folder), "state": "ask", "by": "", "files": {}, "at": time.time()})
        _with_text(record, place.relative_to(folder).as_posix(), there.sha256)
        for name, sha in _scripts(at, folder, there).items():
            _with_text(record, name, sha)
    _announce()


def _recorded(path: str | os.PathLike) -> tuple[Path, str, Optional[dict[str, Any]], Optional[Text]]:
    """The folder that decides about the file, its path below it, the record there, and its text now."""
    at = Path(path).expanduser().absolute()
    parent = at.parent.resolve()
    place = main_place(parent) / at.name
    folder, record = _record(place.parent)
    folder = folder or root_of(parent)
    relative = place.relative_to(folder).as_posix() if place.is_relative_to(folder) else place.name
    return folder, relative, record, _read(at)


def agreed_to(path: str | os.PathLike, shown: str = "") -> bool:
    """Whether the person agreed to this text of the file by its name, or to every file of its folder. Unlike
    :func:`allows` this does not hold for a folder that was in use before the question existed. ``shown`` is the
    ``text_sha256`` of the text that is about to be used: the file may hold another one by now."""
    folder, relative, record, there = _recorded(path)
    if (record or {}).get("state") == "all" and (record or {}).get("by") == "person":
        return True
    return there is not None and (not shown or _is_text(there, shown)) and there.sha256 in _texts(record).get(relative, ()) and \
        _scripts_agreed(Path(path).expanduser().absolute(), folder, record, there)


def scripts_changed(path: str | os.PathLike) -> bool:
    """Whether a script that the file names is not the one the person agreed to with this text of the file."""
    folder, relative, record, there = _recorded(path)
    return there is not None and there.sha256 in _texts(record).get(relative, ()) and \
        not _scripts_agreed(Path(path).expanduser().absolute(), folder, record, there)


def scripts_of(path: str | os.PathLike) -> list[str]:
    """The files of the folder that the file names to be run, which are agreed to with it."""
    folder, _relative_there, _record_there, there = _recorded(path)
    return sorted(_scripts(Path(path).expanduser().absolute(), folder, there)) if there is not None else []


def changed(path: str | os.PathLike) -> bool:
    """Whether the person agreed to the file when it held another text."""
    _folder, relative, record, there = _recorded(path)
    agreed = _texts(record).get(relative, ())
    return bool(agreed) and there is not None and there.sha256 not in agreed


def forgotten_at(path: str | os.PathLike) -> float:
    """When the person last said that no file of the folder counts, or that all of them ask again; 0 for never."""
    return float((_recorded(path)[2] or {}).get("forgotten") or 0.0)


def take_back(path: str | os.PathLike) -> bool:
    """The person does not agree to this text of the file any more; it stays off without a question.
    False when they had not agreed to it."""
    folder, relative, record, there = _recorded(path)
    if there is None or there.sha256 not in _texts(record).get(relative, ()):
        return False
    with _document.changing() as (document, _there):
        kept = document["folders"].get(_key(folder))
        if isinstance(kept, dict):
            _with_text(kept, relative, there.sha256, "declined")
    _announce()
    return True


def waits(path: str | os.PathLike) -> bool:
    """Whether the person is still to be asked about the file: it is off, and they did not say so."""
    if not asks():
        return False
    _folder, relative, record, there = _recorded(path)
    return there is not None and not there.empty and (record or {}).get("state") not in ("all", "off") and \
        there.sha256 not in {*_texts(record).get(relative, ()), *_texts(record, "declined").get(relative, ())}


@contextmanager
def edited_by_person(path: str | os.PathLike) -> Iterator[None]:
    """The person saves this file in OpenProgram's own editor during the block.

    A file that took effect still does with the new text, and a new one is their own. One they have not
    agreed to stays off: a change to a part is not the answer about the rest.
    """
    if not asks():
        yield
        return
    at = Path(path)
    _folder, relative, record, there = _recorded(at)
    theirs = takes_effect(at.as_posix()) and (there is None or there.empty or _in_effect(at)) or \
        there is not None and there.sha256 in _texts(record).get(relative, ())    # a script, too
    yield
    if theirs:
        agree_to(at)


def refusal(found: Review, label: str, folder: str = "", machine_id: str = "") -> dict[str, str]:
    """Why the outside agent ``label`` does not start in the folder of ``found``, as ``message`` and ``zh``; empty
    when it does. ``folder`` names one that no open conversation shows, on the machine ``machine_id``."""
    files = found.stops_engine()
    if not files:
        return {}
    shown = ", ".join(item.path for item in files[:4]) + (", ..." if len(files) > 4 else "")
    if not folder:
        where, where_zh = "this folder", "这个文件夹"
        how = "Review them with /trust in the App, a browser, the terminal chat or the iPhone app, then send the message again."
        how_zh = "请在 App、浏览器、终端聊天或 iPhone App 中用 /trust 查看这些文件，然后重新发送消息。"
    else:
        where, where_zh = folder, f" {folder} "
        command = f'openprogram projects trust "{folder}" --agent {found.engine.removesuffix("-harness")}' + (
            f" --machine {machine_id}" if machine_id else "")
        how, how_zh = f"Review them with: {command}", f"请运行以下命令查看这些文件：{command}"
    return {"message": f"{label} would use files of {where} that you have not agreed to: {shown}. {how}",
            "zh": f"{label} 会使用{where_zh}中你尚未同意的文件：{shown}。{how_zh}"}


def asked_about(folder: str | os.PathLike) -> bool:
    """Whether OpenProgram has, or asks for, an answer about the folder."""
    return asks() and _record(root_of(folder))[1] is not None


def refused_elsewhere(folder: str | os.PathLike, engine: str, label: str) -> dict[str, str]:
    """:func:`refusal` for an agent that is started where the person ran it before, outside OpenProgram. Only a folder
    that OpenProgram asks about counts: in another one nobody could have answered."""
    return {} if not asked_about(folder) else refusal(review(folder, engine), label, str(folder))


def claude_code_settings(found: Review) -> dict[str, Any]:
    """The settings that keep Claude Code from the instruction files that nobody agreed to."""
    return {"claudeMdExcludes": list(found.leave_out)} if found.leave_out else {}


def pending_for_engine(folder: str | os.PathLike, engine: str) -> list[SteeringFile]:
    """The files the harness ``engine`` would read in ``folder`` and the person has not agreed to."""
    return review(folder, engine).for_engine()


__all__ = [
    "ENVIRONMENT", "INSTRUCTIONS", "MAX_SHOWN", "OWN_PLACES", "Review", "Row", "STATES", "SteeringFile", "TOPIC", "Text",
    "agree_to", "agreed_to", "allows", "asked_about", "asks", "begin", "changed", "checkout_of", "claude_code_settings", "decide", "digest", "engine_places", "forgotten_at", "keep_answer",
    "key_there", "main_place", "moved", "opened", "pending_for_engine", "record_there", "refusal", "refused_elsewhere", "review", "root_of",
    "scripts_changed", "scripts_of", "sort_out", "take_back", "trusted_by_person", "uses_every_file", "visible", "waits",
]
