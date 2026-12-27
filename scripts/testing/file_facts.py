"""Reuse pure, per-file analysis across test runs. Never cache a contract's verdict.

A scan still enumerates and reads every source. It can reuse a result only for the
same path, source text, checker and Python version. Keep checks of other files or
machine state outside the reader so a new or removed file is noticed at once.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from typing import TypeVar

T = TypeVar("T")
CACHE_DIRECTORY = "openprogram-file-facts"


def cache_folder() -> Path:
    """The gate's persistent bytecode directory survives its per-run temporary disk."""
    base = Path(sys.pycache_prefix or tempfile.gettempdir())
    return base / CACHE_DIRECTORY


def read_snapshot(path: Path, version: str) -> dict:
    try:
        checksum, _, data = path.read_bytes().partition(b"\n")
        if hashlib.sha256(data).hexdigest().encode() == checksum:
            saved, entries = json.loads(data)
            if version == saved and isinstance(entries, dict):
                return entries
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return {}


def write_snapshot(path: Path, version: str, entries: dict) -> None:
    """A reader sees the old complete snapshot or the new one, even with multiple workers."""
    temporary = None
    try:
        data = json.dumps([version, entries], separators=(",", ":")).encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(hashlib.sha256(data).hexdigest().encode() + b"\n" + data)
        temporary.replace(path)
    except OSError:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def reader_version(*checkers: str) -> str:
    return hashlib.sha256(b"\0".join((
        sys.version.encode(), sys.platform.encode(), Path(__file__).read_bytes(),
        *(Path(checker).read_bytes() for checker in checkers),
    ))).hexdigest()


@contextmanager
def cached_reader(
    read: Callable[[str, str], T], *, checker: str, dependencies: tuple[str, ...] = (),
) -> Iterator[Callable[[str, str], T]]:
    """Wrap a per-file reader for one scan. The checker names all code the reader depends on."""
    identity = f"{Path(checker).name}.{read.__qualname__}"
    file = cache_folder() / (hashlib.sha256(identity.encode()).hexdigest()[:24] + ".facts")
    try:
        version = reader_version(checker, *dependencies)
    except OSError:
        yield read
        return
    stored = read_snapshot(file, version)
    current = {}
    changed = False

    def lookup(name: str, text: str) -> T:
        nonlocal changed
        digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        entry = stored.get(name)
        if isinstance(entry, list) and len(entry) == 2 and entry[0] == digest:
            value = entry[1]
        else:
            value = read(name, text)
            changed = True
        current[name] = [digest, value]
        return value

    yield lookup
    if changed or len(current) != len(stored):
        write_snapshot(file, version, current)


def scan_files(
    sources: Iterable[tuple[str, str]], read: Callable[[str, str], T], *, checker: str,
) -> Iterator[tuple[str, T]]:
    """Yield the JSON-compatible values of a reader defined entirely in the checker."""
    with cached_reader(read, checker=checker) as lookup:
        for name, text in sources:
            yield name, lookup(name, text)
