"""Bounded, source-only explorer cache with filesystem dependency validation.

An answer is built from the Program sources, which takes one to two seconds of
processor time for an application's call logic, so the answers with a stored
identity are also kept in the state's cache folder (:class:`StoredAnswers`)
and a restarted Worker does not analyse unchanged sources again."""
from __future__ import annotations

import ast
from collections import OrderedDict
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from functools import lru_cache, wraps
import hashlib
import json
import logging
import os
from pathlib import Path
from threading import RLock

from openprogram.host._platform import json_codec

_log = logging.getLogger(__name__)

_context: ContextVar[tuple[dict, dict] | None] = ContextVar("programs_analysis", default=None)


def stamp(path: Path) -> tuple | None:
    try:
        info = path.stat()
        return (os.fspath(path), info.st_dev, info.st_ino, info.st_mode,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        return None


def watch(path: Path) -> None:
    context = _context.get()
    if context is not None and path not in context[0]:
        context[0][path] = stamp(path)


def request_memo(fn):
    """Reuse catalog discovery within one request, never across catalog owners."""
    @wraps(fn)
    def wrapped(*args):
        context = _context.get()
        if context is None:
            return fn(*args)
        key = (fn, args)
        if key not in context[1]:
            context[1][key] = fn(*args)
        return context[1][key]
    return wrapped


@lru_cache(maxsize=512)
def _parse(path: Path, signature: tuple | None) -> ast.Module:
    # Signature participates in the key; parse failures are intentionally uncached.
    return ast.parse(path.read_text(encoding="utf-8"))


def parsed_source(path: Path) -> ast.Module:
    watch(path)
    return _parse(path, stamp(path))


def _digest(value) -> str:
    return hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()


class StoredAnswers:
    """The answers of earlier Workers, one file for each kind and path.

    ``identity(kind, path)`` names everything besides the files an answer was
    read from that decides it, in terms that hold in another process, or is
    ``None`` for an answer that is not stored. An answer is used only when
    that identity and the stamp of every file it was read from still agree;
    otherwise it is built again and replaces the stored one.
    """

    KEPT = 32

    def __init__(self, folder: Callable[[], Path], identity: Callable[[str, str], object]):
        self._folder = folder
        self.identity = identity

    def _file(self, kind: str, path: str) -> Path:
        return self._folder() / f"{_digest((kind, path))}.json"

    def read(self, kind: str, path: str) -> tuple[dict, dict] | None:
        identity = self.identity(kind, path)
        if identity is None:
            return None
        try:
            stored = json.loads(self._file(kind, path).read_text(encoding="utf-8"))
            if stored["identity"] != _digest(identity):
                return None
            dependencies = {name: stamp(name) for name in map(Path, stored["files"])}
            if stored["stamps"] != _digest(_stamps(dependencies.items())):
                return None
            result = stored["result"]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            _log.debug("stored Programs answer unreadable; it is built again", exc_info=True)
            return None
        return (result, dependencies) if isinstance(result, dict) and "revision" in result else None

    def write(self, kind: str, path: str, identity: object, result: dict, dependencies: dict) -> None:
        """Keep an answer whose analysis began under ``identity``. One during
        which a setting or a tool changed belongs to neither and is not kept."""
        from openprogram.host._platform.filesystem import write_json_atomic

        if identity is None or identity != self.identity(kind, path):
            return
        target = self._file(kind, path)
        try:
            write_json_atomic(target, {
                "identity": _digest(identity),
                "files": [os.fspath(name) for name in dependencies],
                "stamps": _digest(_stamps(dependencies.items())),
                "result": result,
            }, indent=None)
            kept = sorted(target.parent.glob("*.json"), key=lambda file: file.stat().st_mtime_ns)
            for old in kept[:-self.KEPT]:
                old.unlink(missing_ok=True)
        except (OSError, TypeError, ValueError):
            _log.debug("Programs answer not stored", exc_info=True)


def _stamps(items: Iterable[tuple[Path, tuple | None]]) -> list:
    return [(os.fspath(path), value) for path, value in items]


class CatalogCache:
    def __init__(self, stored: StoredAnswers | None = None):
        self._stored = stored
        self._entries: OrderedDict[tuple, tuple[dict, dict]] = OrderedDict()
        self._lock = RLock()

    def get(self, kind: str, path: str, revision: str, identity, build) -> dict:
        # FastAPI sync endpoints may execute concurrently. Publish only a complete
        # response; serialize discovery to avoid duplicate cold parsing.
        with self._lock:
            dependencies: dict = {}
            token = _context.set((dependencies, {}))
            try:
                key = (identity(), kind, path)
                cached = self._entries.get(key)
                if cached is not None and all(stamp(p) == value for p, value in cached[1].items()):
                    result = cached[0]
                    self._entries.move_to_end(key)
                elif self._stored is not None and (kept := self._stored.read(kind, path)) is not None:
                    result = kept[0]
                    self._keep(key, kept)
                else:
                    began_as = self._stored.identity(kind, path) if self._stored is not None else None
                    result = build(path)
                    encoded = json_codec.dumps(result, sort_keys=True)
                    digest = hashlib.sha256(encoded).hexdigest()
                    result = {**result, "revision": digest}
                    # Dependencies sampled before a read must still match after
                    # analysis. An in-flight edit gets rechecked on the next poll.
                    if all(stamp(p) == value for p, value in dependencies.items()):
                        self._keep(key, (result, dependencies))
                        if self._stored is not None:
                            self._stored.write(kind, path, began_as, result, dependencies)
                if revision == result["revision"]:
                    return {"revision": revision, "unchanged": True}
                return result
            finally:
                _context.reset(token)

    def _keep(self, key: tuple, entry: tuple[dict, dict]) -> None:
        self._entries[key] = entry
        self._entries.move_to_end(key)
        while len(self._entries) > 128:
            self._entries.popitem(last=False)
