"""Choose tests by the code they executed, from what ``record_executed.py`` wrote.

The store is ``<git common dir>/openprogram-gate/executed.sqlite``. For every
test file it holds the functions its last two complete runs executed, each with
a hash of its text and the lines, and the files it read. A record therefore
stays valid when other code changes. Equal parts are stored once.

A change is compared by function (``source_units.py``) between the parent and
the tree under test:

* a changed statement selects the test files that executed it, an inserted one
  those that executed a statement beside it;
* a changed name of a module (constant, import, default of a parameter, class)
  selects those that executed a statement which uses the name, also through
  other names made from it;
* code that ran during an import, or in a function that keeps its result,
  counts as a change of the names made there, or of that function;
* a data file selects those that read it, a new or removed one also those that
  listed its folder.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from functools import cache, lru_cache
import hashlib
import json
import os
from pathlib import Path
import pickle
import re
import sqlite3
import subprocess
import time
from typing import Callable, Iterable
import zlib

from scripts.testing.record_executed import IMPORT, KEPT, READ
from scripts.testing import execution_index
from scripts.testing.source_facts import module_name
from scripts.testing.source_units import Change, Source, Uses, difference, parsed, uses

STORE_VARIABLE = "OPENPROGRAM_TEST_EXECUTED_STORE"
#: Runs of a test file that count together: threads and timing make two runs differ a little.
RUNS_KEPT = 2
#: Files of which it is kept what they make of the names they use.
USES_KEPT = 12_000
#: A name used in more files than this says nothing about who uses the one that changed.
COMMON_NAME = 400
#: A record in which more functions have changed since is no longer relied on alone.
OUTDATED = 40

_TABLES = """
create table if not exists path (id integer primary key, name text unique);
create table if not exists content (id integer primary key, path integer, key text unique, blob text, data blob);
create index if not exists content_path on content (path);
create table if not exists run (id integer primary key, owner text, blob text, time real, unrecorded integer, others integer);
create index if not exists run_owner on run (owner);
create table if not exists ran (content integer, run integer, primary key (content, run)) without rowid;
create index if not exists ran_run on ran (run);
create table if not exists uses (blob text primary key, reader text, data blob);
create table if not exists line_index (blob text primary key, reader text, data blob);
"""


def store_of(root: Path) -> Path | None:
    if given := os.environ.get(STORE_VARIABLE):
        return Path(given)
    done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                          cwd=root, capture_output=True, text=True)
    return Path(done.stdout.strip()) / "openprogram-gate" / "executed.sqlite" if done.returncode == 0 else None


def _connect(store: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(store, timeout=60)
    connection.executescript(_TABLES)
    return connection


def blob_of(data: bytes) -> str:
    """The name Git gives this content."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


# -------------------------------------------------------------------- keeping


@dataclass
class _Seen:
    paths: dict[str, set[int]] = field(default_factory=dict)
    tests: int = 0
    started: int = 0  # Python processes
    reported: int = 0  # those of them that recorded
    others: int = 0
    skipped: int = 0  # tests of which it is not known what they execute

    def add(self, found: dict[str, Iterable[int]]) -> None:
        for path, lines in found.items():
            self.paths.setdefault(path, set()).update(lines)


def _collected(folder: Path) -> dict[tuple, _Seen]:
    """What all processes of a run wrote, by owner; a test file is ``("test", path)``."""
    seen: dict[tuple, _Seen] = {}

    def of(owner: tuple) -> _Seen:
        return seen.setdefault(owner, _Seen())

    for path in folder.glob("process-*"):
        with path.open("rb") as stream:
            while True:
                try:
                    part = pickle.load(stream)
                except (EOFError, pickle.UnpicklingError):
                    break  # the process was ended while it wrote
                test = of(("test", part["test"]))
                test.tests += part["tests"]
                test.started += part["python"]
                test.others += part["others"]
                for owner, found in part["found"].items():
                    (of(owner) if owner else test).add(found)
    for path in folder.glob("child-*"):
        # The memory map is filled from the start with newline-terminated records.
        # Its unwritten tail is usually close to two MiB. A signal may interrupt
        # a write, so preserve gaps before the final record.
        data = path.read_bytes()
        end = data.find(b"\0")
        if end >= 0:
            data = data[:end] if data.count(b"\0", end) == len(data) - end else data.rstrip(b"\0")
        lines = data.decode("utf-8", "replace").split("\n")
        kind, _tab, name = lines[0].partition("\t")
        test = of(("test", name))
        test.reported += kind == "first"
        for line in lines[1:]:
            fields = line.split("\t")
            if fields[0] in ("started", "other"):
                test.started += fields[0] == "started"
                test.others += fields[0] == "other"
            elif len(fields) == 5 and fields[4].isdigit():
                owner = test if fields[0] == "own" else of((fields[0], fields[1], int(fields[2])))
                owner.paths.setdefault(fields[3], set()).add(int(fields[4]))
    return seen


class _Reader:
    """Files of the tree a run was made in, as records describe them."""

    def __init__(self, root: Path, db: sqlite3.Connection) -> None:
        self.root = root
        self.indices = execution_index.Store(db)
        self.blob = cache(self._blob)
        self.source = cache(self._source)
        self.content_id = cache(self._keep_content)
        self.there = cache(lambda path: (root / path).exists())

    def _blob(self, path: str) -> str:
        try:
            return blob_of((self.root / path).read_bytes())
        except OSError:
            return ""

    def _source(self, path: str) -> execution_index.Index | None:
        try:
            return self.indices.index((self.root / path).read_text(encoding="utf-8", errors="replace")) if path.endswith(".py") else None
        except OSError:
            return None

    def _content(self, path: str, lines: frozenset[int]) -> tuple[str, dict]:
        """Unit -> its hash and the executed lines, counted from its first."""
        source = self.source(path) if lines - {READ} else None
        units: dict[str, list] = {}
        if READ in lines:
            units["read"] = ["", "0"]
        for line in lines - {READ} if source else ():
            unit = source.at.get(line)
            if unit is None:
                units.setdefault("module", ["", "0"])
                continue
            entry = units.setdefault(f":{unit.name}", [unit.digest, 0])
            entry[1] |= 1 << line - unit.first
        return self.blob(path), {name: [text, mask if isinstance(mask, str) else f"{mask:x}"] for name, (text, mask) in sorted(units.items())}

    def owner(self, owner: tuple) -> str | None:
        """The name a record is kept under. What an import executed belongs to the names of its statement."""
        kind, path, *line = owner
        if kind == "test":
            return path or None
        source = self.source(path)
        if source is None:
            return None
        if kind == KEPT:
            unit = source.at.get(line[0])
            return f"{KEPT}\t{path}\t{unit.name}" if unit else None
        return f"{IMPORT}\t{path}\t{source.imported(line[0])}"

    def _keep_content(self, path: str, lines: frozenset[int]) -> int:
        db = self.indices.db
        blob, units = self._content(path, lines)
        data = json.dumps(units, separators=(",", ":"))
        key = hashlib.sha1(f"{path}\0{data}".encode(), usedforsecurity=False).hexdigest()
        found = db.execute("select id, blob from content where key = ?", (key,)).fetchone()
        if found:
            if found[1] != blob:
                db.execute("update content set blob = ? where id = ?", (blob, found[0]))
            return found[0]
        db.execute("insert or ignore into path (name) values (?)", (path,))
        return db.execute("insert into content (path, key, blob, data) select id, ?, ?, ? from path where name = ?",
                          (key, blob, zlib.compress(data.encode()), path)).lastrowid


def keep(folder: Path, root: Path, store: Path) -> int:
    """Add a run's records; returns for how many test files.

    Only a test file of which every test ran and passed replaces an earlier
    record: one that failed stopped somewhere.
    """
    try:
        outcomes = json.loads((folder / "outcomes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    store.parent.mkdir(parents=True, exist_ok=True)
    try:
        db = _connect(store)
    except sqlite3.OperationalError:
        raise  # in use for too long, or no room
    except sqlite3.DatabaseError:
        store.unlink()  # no store any more; the next runs fill a new one
        db = _connect(store)
    with closing(db):
        return _record(folder, root, db, outcomes)


def _record(folder: Path, root: Path, db: sqlite3.Connection, outcomes: dict) -> int:
    reader = _Reader(root, db)
    whole: dict[str, _Seen] = {}
    for owner, seen in _collected(folder).items():
        name = reader.owner(owner)
        if name is None:
            continue
        if owner[0] == "test":
            outcome = outcomes.get(name)
            if not outcome or outcome["failed"] or not outcome["tests"] or seen.tests < outcome["tests"]:
                continue
            seen.skipped = outcome.get("skipped", 0)
            whole[name] = seen
        else:
            whole.setdefault(name, _Seen()).add(seen.paths)
    if not whole:
        return 0
    with db:
        db.execute("begin immediate")
        for name, seen in whole.items():
            blob = reader.blob(name) if "\t" not in name else ""
            run = db.execute("insert into run (owner, blob, time, unrecorded, others) values (?, ?, ?, ?, ?)",
                             (name, blob, time.time(), max(0, seen.started - seen.reported) + seen.skipped, seen.others)).lastrowid
            # A name opened relative to an open folder, which is not said, can be of any folder.
            db.executemany("insert or ignore into ran values (?, ?)",
                           ((reader.content_id(path, frozenset(lines)), run) for path, lines in seen.paths.items()
                            if path != name and reader.there(path)))
            old = db.execute("select id from run where owner = ? order by id desc limit -1 offset ?", (name, RUNS_KEPT)).fetchall()
            db.executemany("delete from ran where run = ?", old)
            db.executemany("delete from run where id = ?", old)
        reader.indices.save(USES_KEPT)
        _drop_unused(db, root)
    return sum("\t" not in name for name in whole)


def _drop_unused(db: sqlite3.Connection, root: Path) -> None:
    """Test files that are gone, and parts no record has any more. This bounds the store."""
    limit = time.time() - 30 * 86_400
    gone = [(run,) for run, owner, when in db.execute("select id, owner, time from run").fetchall()
            if when < limit and not (root / owner.split("\t")[-2 if "\t" in owner else 0]).exists()]
    db.executemany("delete from ran where run = ?", gone)
    db.executemany("delete from run where id = ?", gone)
    db.execute("delete from content where id not in (select content from ran)")
    db.execute("delete from path where id not in (select path from content)")


# ------------------------------------------------------------------- choosing


@dataclass
class Reached:
    """The test files a change reaches by what they executed."""

    #: Test file -> what of the change it executed, and how directly (higher is more).
    tests: dict[str, str] = field(default_factory=dict)
    weight: dict[str, float] = field(default_factory=dict)
    #: Each part of the change -> the test files that executed it.
    parts: dict[str, set[str]] = field(default_factory=dict)
    #: Test file -> how many files of the repository it executes or reads.
    size: dict[str, int] = field(default_factory=dict)
    #: Test files with a record of their present text that can be relied on alone.
    recorded: set[str] = field(default_factory=set)
    #: Those that start programs which are not Python, whose reads are not known.
    others: set[str] = field(default_factory=set)


class _Parent:
    """The files of a commit, of which the changed Python ones are read at once."""

    def __init__(self, root: Path, commit: str, changed: Iterable[str]) -> None:
        listed = subprocess.run(["git", "ls-tree", "-r", "-z", "--full-tree", commit], cwd=root, check=True,
                                capture_output=True, text=True).stdout
        self.blobs = {path: meta.split(" ")[2] for meta, _tab, path in (one.partition("\t") for one in listed.split("\0") if one)}
        wanted = [path for path in sorted(changed) if path in self.blobs and path.endswith(".py")]
        output = subprocess.run(["git", "cat-file", "--batch"], cwd=root, check=True, capture_output=True,
                                input="".join(f"{self.blobs[path]}\n" for path in wanted).encode()).stdout
        self.texts: dict[str, str] = {}
        at = 0
        for path in wanted:
            end = output.index(b"\n", at)
            size = int(output[at:end].split()[2])
            self.texts[path] = output[end + 1:end + 1 + size].decode("utf-8", "replace")
            at = end + size + 2

    def read(self, path: str) -> str | None:
        return self.texts.get(path)


def _member_files(root: Path, members: set[str]) -> dict[str, set[str]]:
    """Find whole words in tracked Python files. Scan once for a large change.

    Git is faster for one or two names. Its cost grows with the number of
    patterns, so for a larger set intersect each file's words with the names.
    Keep Git's matching of non-ASCII identifiers in both cases.
    """
    paths = ["openprogram/*.py", "tests/*.py", "scripts/*.py"]
    found: dict[str, set[str]] = {name: set() for name in members}
    batch = {name.encode(): name for name in members if name.isascii() and name.isidentifier()}
    if len(batch) > 2:
        files = subprocess.run(["git", "ls-files", "-z", "--", *paths], cwd=root, capture_output=True, check=True)
        words = re.compile(rb"\w+")
        for relative in files.stdout.split(b"\0")[:-1]:
            path = root / relative.decode()
            if path.is_symlink():
                continue
            try:
                source = path.read_bytes()
            except (FileNotFoundError, IsADirectoryError):
                continue  # deleted in the working tree
            for word in batch.keys() & words.findall(source):
                locations = found[batch[word]]
                if len(locations) <= COMMON_NAME:
                    locations.add(relative.decode())
        members = members.difference(batch.values())
    for member in members:
        done = subprocess.run(["git", "grep", "-l", "-z", "-w", "-F", "-e", member, "--", *paths],
                              cwd=root, capture_output=True)
        if done.returncode not in (0, 1):
            done.check_returncode()
        found[member] = set(done.stdout.decode().split("\0")[:-1])
    return found


class Choice:
    """One comparison of a parent and the tree on disk with the records."""

    def __init__(self, store: Path, root: Path, base: str, changed: Iterable[str], importers: dict[str, set[str]]) -> None:
        self.db = _connect(store)
        self.root, self.importers = root, importers
        self.changed = set(changed)
        self.parent = _Parent(root, base, self.changed)
        self.runs = {run: (owner, blob, unrecorded, others) for run, owner, blob, unrecorded, others in
                     self.db.execute("select id, owner, blob, unrecorded, others from run")}
        self.rows = cache(self._rows)
        self.before = cache(self._before)
        self.uses = cache(self._uses)
        self.indices = execution_index.Store(self.db)
        self.reader = self.indices.reader
        self.index = cache(self._index)
        self._text = cache(self._text)
        self._now = cache(self._now)
        self._name = cache(self._name)
        self._member = cache(self._member)
        self.new_uses: list[tuple[str, str, bytes]] = []
        self.done: set[tuple] = set()

    def _rows(self, path: str) -> list[tuple[str, dict[str, tuple[str, int]]]]:
        """Who executed something of a file or read it, and what."""
        found = []
        units: dict[int, dict] = {}
        for content, data, run in self.db.execute(
                "select content.id, content.data, ran.run from path join content on content.path = path.id"
                " join ran on ran.content = content.id where path.name = ?", (path,)):
            if content not in units:
                units[content] = {name: (text, int(mask, 16)) for name, (text, mask) in json.loads(zlib.decompress(data)).items()}
            if run in self.runs:
                found.append((self.runs[run][0], units[content]))
        return found

    def _before(self, path: str) -> Source | None:
        """The parent's version, which is the one on disk for a file that did not change."""
        text = self._text(path)
        return parsed(text) if text is not None else None

    def _index(self, path: str) -> execution_index.Index | None:
        text = self._text(path)
        return self.indices.index(text) if text is not None else None

    def _uses(self, path: str) -> Uses | None:
        """What a file makes of the names it uses; reading it takes some 20 ms, so it is kept by content."""
        text = self._text(path)
        if text is None:
            return None
        blob = blob_of(text.encode("utf-8", "surrogatepass"))
        if kept := self.db.execute("select data from uses where blob = ? and reader = ?", (blob, self.reader)).fetchone():
            return Uses(*json.loads(zlib.decompress(kept[0])))
        # Imported neighbours can number in the thousands. Keep their Uses,
        # not a syntax tree for every file until all comparisons finish.
        source = self.before(path) if path in self.changed else parsed(text)
        if source is None:
            return None
        found = uses(source)
        self.new_uses.append((blob, self.reader, zlib.compress(json.dumps([found.words, found.modules, found.units, found.classes]).encode(), 1)))
        return found

    def keep_uses(self) -> None:
        with self.db:
            self.indices.save(USES_KEPT)
            self.db.executemany("insert or replace into uses values (?, ?, ?)", self.new_uses)
            self.db.execute("delete from uses where rowid <= (select max(rowid) from uses) - ?", (USES_KEPT,))

    # Each of these returns the owners of records it finds: test files, imports and kept results.

    def _executed(self, path: str, unit: str, lines: frozenset[int] | None) -> set[str]:
        if path in self.changed:
            source = self.before(path)
            present = source.units[unit].digest if source and unit in source.units else None
        else:
            found_uses = self.uses(path)
            present = found_uses.units.get(unit) if found_uses else None
        mask = sum(1 << line for line in lines) if lines is not None else 0
        found = set()
        for owner, units in self.rows(path):
            entry = units.get(f":{unit}")
            # Lines count only while the function is the one that was recorded.
            if entry and (lines is None or present is None or entry[0] != present or entry[1] & mask):
                found.add(owner)
        return found

    def _of_module(self, path: str) -> set[str]:
        """Those that executed anything of a module, and the tests that import it themselves."""
        return {owner for owner, units in self.rows(path) if units.keys() - {"read"}} | {
            one for one in self.importers.get(path, ()) if _is_test(one)}

    def _using(self, files: Iterable[str], wanted: Callable[[str, Uses], tuple]) -> tuple[set[str], set[tuple[str, str]]]:
        """Those that executed a statement which uses something, and the names modules make from it."""
        owners: set[str] = set()
        names: set[tuple[str, str]] = set()
        for user in files:
            found = self.uses(user)
            if found is None:
                continue
            units, bound, whole = wanted(user, found)
            if _is_test(user):
                if units or bound or whole:
                    owners.add(user)
                continue
            for unit, lines in units.items():
                owners |= self._executed(user, unit, lines)
            names |= {(user, name) for name in bound}
            if whole:
                owners |= self._of_module(user)
        return owners, names

    def _text(self, path: str) -> str | None:
        if path in self.changed:
            return self.parent.read(path)
        try:
            return (self.root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None

    def _name(self, path: str, word: str) -> frozenset[str]:
        """Everyone a name of a module matters to, followed through what is made from it."""
        owners: set[str] = set()
        pending, seen = [(path, word)], {(path, word)}
        while pending:
            where, name = pending.pop()
            module = module_name(where).rpartition(".")[2]
            found, made = self._using([where, *self.importers.get(where, ())], lambda user, its: (
                its.of_own(name) if user == where else its.of_module(module, name)))
            owners |= found
            source = self.uses(where)
            if source and name in source.classes:
                for unit in source.units:
                    if unit.startswith(f"{name}."):
                        owners |= self._executed(where, unit, None)
            for one in made - seen:
                seen.add(one)
                pending.append(one)
        return frozenset(owners)

    def _member(self, path: str, owner: str, member: str) -> frozenset[str]:
        """Everyone that touches a class and executed a statement which uses this member of any class."""
        name = owner.partition(".")[0]
        touching = self._name(path, name)
        node = next((one.classes[owner] for one in (self.before(path), self._now(path)) if one and owner in one.classes), None)
        special = member.startswith("__") and member.endswith("__")
        if special or node is None or node.decorator_list:
            return touching
        files = self.member_files[member]
        if len(files) > COMMON_NAME:
            return touching
        users, _made = self._using(files, lambda _user, its: its.of_member(member))
        # One that nothing here uses is called from outside, when the class has a base.
        return touching & users if users or not node.bases else touching

    def _now(self, path: str) -> Source | None:
        try:
            return parsed((self.root / path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return None

    def reached(self, tests: Iterable[str]) -> Reached:
        result = Reached()
        changes = {path: difference(self.before(path), self._now(path)) for path in sorted(self.changed)
                   if path.endswith(".py") and not _is_test(path)}
        self.member_files = _member_files(self.root, {member for change in changes.values()
                                                       for _owner, member in change.members
                                                       if not (member.startswith("__") and member.endswith("__"))})
        for path in sorted(self.changed):
            there, before = (self.root / path).is_file(), path in self.parent.blobs
            readers = {owner for owner, units in self.rows(path) if "read" in units}
            if there != before:
                folder = path.rpartition("/")[0]
                readers |= {owner for owner, units in self.rows(f"{folder}/") if "read" in units}
            self._touch(result, readers, f"read {path}")
            if path in changes:
                change = changes[path]
                for unit, lines in change.units.items():
                    self._touch(result, self._executed(path, unit, lines), f"executed {path}::{unit}")
                for name in change.names:
                    self._touch(result, self._name(path, name), f"uses {name} of {path}")
                for owner, member in change.members:
                    self._touch(result, self._member(path, owner, member), f"uses {owner}.{member} of {path}")
                if change.whole:
                    self._touch(result, self._of_module(path), f"executed something of {path}")
        self._outdated(result, changes)
        wanted = set(tests)
        result.tests = {test: why for test, why in result.tests.items() if test in wanted}
        counted = dict(self.db.execute("select run, count(*) from ran group by run"))
        for run, (owner, blob, unrecorded, others) in self.runs.items():
            result.size[owner] = max(result.size.get(owner, 0), counted.get(run, 0))
            if owner in wanted and not unrecorded and blob == self.parent.blobs.get(owner):
                result.recorded.add(owner)
            if others:
                result.others.add(owner)
        result.recorded -= self.unsure | {owner for owner, _blob, unrecorded, _others in self.runs.values() if unrecorded}
        return result

    def _touch(self, result: Reached, owners: Iterable[str], why: str) -> None:
        """Note the tests; go on from an import or a kept result to who depends on it."""
        pending = [(frozenset(owners), why)]
        while pending:
            found, reason = pending.pop()
            tests = [one for one in found if "\t" not in one]
            result.parts.setdefault(why, set()).update(tests)
            for test in tests:
                result.tests.setdefault(test, reason)
                result.weight[test] = result.weight.get(test, 0.0) + 1 / len(tests)
            for one in found:
                if "\t" not in one or one in self.done:
                    continue
                self.done.add(one)
                kind, path, name = one.split("\t")
                if _is_test(path):  # it made the cases of its tests by this
                    pending.append((frozenset((path,)), f"{reason}, at the import of the test"))
                    continue
                if kind == KEPT:
                    pending.append((frozenset(self._executed(path, name, None)), f"{reason}, kept by {name}"))
                    name = name.rpartition(".")[2].partition("#")[0]
                for word in filter(None, name.split(",")):
                    pending.append((self._name(path, word), f"{reason}, through {word} of {path}"))
                if not name:
                    pending.append((frozenset(self._of_module(path)), f"{reason}, at the import of {path}"))

    def _outdated(self, result: Reached, changes: dict[str, Change]) -> None:
        """A function that changed since a test was recorded may call others by now. Where it
        names something of this change, the test counts as reached."""
        words = {word for change in changes.values() for word in (
            *(unit.rpartition(".")[2].partition("#")[0] for unit in change.units), *change.names,
            *(member for _owner, member in change.members))}
        since: dict[str, set[str]] = {}
        lines: dict[str, list[str]] = {}
        # This is only a name match. A common word in hundreds of old files is
        # one possible dependency, not hundreds of different changed functions.
        possible: dict[str, set[str]] = {}
        for content, path, blob in self.db.execute(
                "select content.id, path.name, content.blob from content join path on path.id = content.path").fetchall():
            if not path.endswith(".py") or self.parent.blobs.get(path, "") == blob:
                continue
            data, = self.db.execute("select data from content where id = ?", (content,)).fetchone()
            recorded = {name[1:]: value[0] for name, value in json.loads(zlib.decompress(data)).items() if name.startswith(":")}
            if not recorded:
                continue
            source = self.index(path)
            stale = [name for name, text in recorded.items()
                     if source is None or name not in source.units or source.units[name].digest != text]
            if not stale:
                continue
            named: set[str] = set()
            if source is not None and words:
                if path not in lines:
                    lines[path] = self._text(path).splitlines()
                for name in stale:
                    if unit := source.units.get(name):
                        named.update(words & _words("\n".join(lines[path][unit.first - 1:unit.last])))
            for run, in self.db.execute("select run from ran where content = ?", (content,)):
                owner = self.runs[run][0] if run in self.runs else ""
                since.setdefault(owner, set()).update(f"{path}:{name}" for name in stale)
                if owner and "\t" not in owner:
                    for word in named:
                        possible.setdefault(word, set()).add(owner)
        for word, owners in sorted(possible.items()):
            self._touch(result, owners, f"executed code that changed since recording and mentions {word}")
        self.unsure = {owner for owner, stale in since.items() if len(stale) > OUTDATED}

    def close(self) -> None:
        self.db.close()
        # Bound method caches form cycles. Release their contents now, before
        # comparing the next commit or starting the pytest workers.
        for lookup in (self.rows, self.before, self.uses, self.index, self._text, self._now, self._name, self._member):
            lookup.cache_clear()
        self.new_uses.clear()


@lru_cache(maxsize=4096)
def _words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[A-Za-z_]\w*", text))


def most_focused(reached: Reached, wider: Iterable[str], enough: float) -> set[str]:
    """Test files that imports do not lead to: for each part of the change as many as make
    ``enough`` with those that they do lead to, first those that execute least beside it.

    A function on the way of every turn is executed by a thousand test files. A few of them
    find what breaks for all.
    """
    known, chosen = set(wider), set()
    for tests in reached.parts.values():
        inside = tests & known
        further = sorted((test for test in tests - known if test in reached.tests),
                         key=lambda test: (reached.size.get(test, 0), test))
        chosen.update(further[:int(min(len(further), max(0, enough - len(inside))))])
    return chosen


def _is_test(path: str) -> bool:
    return path.startswith("tests/") and path.rpartition("/")[2].startswith("test_")


def reached_by(changed: Iterable[str], root: Path, base: str, tests: Iterable[str],
               importers: dict[str, set[str]], store: Path | None = None) -> Reached | None:
    """What a change since ``base`` reaches, or None without any record."""
    store = store or store_of(root)
    if store is None or not store.is_file():
        return None
    try:
        choice = Choice(store, root, base, changed, importers)
        try:
            reached = choice.reached(tests) if choice.runs else None
            choice.keep_uses()
            return reached
        finally:
            choice.close()
    except (OSError, sqlite3.Error, subprocess.CalledProcessError, zlib.error, ValueError):
        return None  # an unreadable store or a commit Git dropped: the wider rule decides
