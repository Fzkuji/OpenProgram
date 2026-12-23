"""The releases of the development runtime (``~/.openprogram-dev/runtime``).

Each deploy that changes a file installs beside what runs, never over it::

    runtime/releases/<id>/<cpython>/   a whole Python prefix with the packages of one deploy
    runtime/releases/<id>/release.json what it was built from; written last, so without it a
                                       release is an interrupted install
    runtime/bin/python                 link to the interpreter of the release in use: the pointer

A process computes ``sys.prefix`` from the link's target when it starts, so it
imports from its own release until it ends, whatever is deployed meanwhile.
The macOS helper of the Worker follows the same link
(``scripts/release/mac-runtime-main.c``). ``RUNNING_RECORD`` of
``served_version`` says which releases a running Worker still reads.

This is not the version store of an official install (``runtime_layout``): a
development release has no seal, no boot guard and no signed manifest, and
``runtime_layout.managed`` stays false for it.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .filesystem import replace_file, write_json_atomic
from .runtime_layout import CurrentRuntime, require_id, valid_id

FOLDER = "releases"
RECORD = "release.json"
_MANIFEST = "runtime-manifest.json"


@dataclass(frozen=True)
class Releases:
    """The releases below one runtime folder."""

    root: Path

    @property
    def pointer(self) -> Path:
        return self.root / "bin" / "python"

    @property
    def folder(self) -> Path:
        return self.root / FOLDER

    def version(self, release: str) -> Path:
        return self.folder / require_id(release, "release id")

    def record(self, release: str) -> dict:
        """What ``release`` was built from; raises for one that was not finished."""
        value = json.loads((self.version(release) / RECORD).read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not valid_id(value.get("prefix")):
            raise ValueError(f"release record of {release} is invalid")
        return value

    def write_record(self, release: str, value: dict) -> None:
        write_json_atomic(self.version(release) / RECORD, value)

    def prefix(self, release: str) -> Path:
        """``sys.prefix`` of the processes that run from ``release``."""
        return self.version(release) / self.record(release)["prefix"]

    def python(self, release: str) -> Path:
        """The release's own interpreter, whatever the pointer names."""
        return self.prefix(release) / self.record(release)["interpreter"]

    def site_packages(self, release: str) -> Path:
        prefix = self.prefix(release)
        if os.name == "nt":
            return prefix / "Lib" / "site-packages"
        return next(iter(sorted((prefix / "lib").glob("python3*/site-packages"))), prefix / "lib")

    def finished(self) -> list[str]:
        """The complete releases, oldest first (ids start with the time)."""
        if not self.folder.is_dir():
            return []
        return sorted(path.name for path in self.folder.iterdir()
                      if valid_id(path.name) and (path / RECORD).is_file())

    def named(self) -> str | None:
        """The release a process started now runs from; None before the first one."""
        try:
            target = Path(os.path.normpath(self.pointer.parent / os.readlink(self.pointer)))
            name = target.relative_to(self.folder).parts[0]
        except (OSError, ValueError, IndexError):
            return None
        return name if valid_id(name) else None

    def in_use(self) -> str | None:
        """The release the pointer names, or None when there is none or its record cannot be read."""
        name = self.named()
        try:
            return name if name is not None and self.record(name) else None
        except (OSError, ValueError):
            return None

    def point(self, target: str | Path) -> None:
        """Make ``target``, an interpreter, the one every later start uses.

        The link has to be one of the file: Python follows a linked executable
        to find its prefix, but not a linked folder above it.
        """
        staged = self.pointer.with_name(f".{self.pointer.name}.{os.getpid()}.tmp")
        self.pointer.parent.mkdir(parents=True, exist_ok=True)
        staged.unlink(missing_ok=True)
        staged.symlink_to(target)
        replace_file(staged, self.pointer)

    def interpreter(self, release: str) -> str:
        """The pointer's target for ``release``, relative so that a copy of the runtime stays inside itself."""
        return os.path.relpath(self.python(release), self.pointer.parent)


def running(prefix: str | Path | None = None) -> CurrentRuntime | None:
    """The development release this process runs from, or None anywhere else."""
    folder = Path(os.path.realpath(sys.prefix if prefix is None else prefix)).parent
    root = folder.parent.parent
    if folder.parent.name != FOLDER or not valid_id(folder.name):
        return None
    if not (folder / RECORD).is_file() or not (root / _MANIFEST).is_file():
        return None
    return CurrentRuntime(Releases(root), folder.name)


def own_interpreter() -> str:
    """The interpreter of a child that has to run the code this process loaded.

    ``sys.executable`` follows the pointer, which a deploy moves while this
    process goes on: to new pages, or until its successor takes over.
    """
    runtime = running()
    return str(runtime.layout.python(runtime.version)) if runtime is not None else sys.executable


def read_by_children() -> tuple[str, ...]:
    """What a child started from ``sys.executable`` reads before its own code, for a sandbox that hides the rest.

    The interpreter is found through the pointer, which a deploy of new pages
    moves to a release this process does not run from. The macOS helper loads
    its Python library from ``python/``, the prefix it was built with.
    """
    runtime = running()
    if runtime is None:
        return ()
    root, pointer = runtime.layout.root, runtime.layout.pointer
    found = (pointer.parent, Path(os.path.realpath(pointer)).parent.parent, root / "python")
    return tuple(str(path) for path in found if path.is_dir())


def terminal_ui(site: Path) -> tuple[Path, Path]:
    """``(bundle, node)`` of the terminal UI of the release with this ``site-packages``.

    The wheel carries the bundle and the locked Playwright package brings
    Node.js: both belong to the release, so a running client keeps its own
    while another release is deployed.
    """
    node = site / "playwright" / "driver" / ("node.exe" if sys.platform == "win32" else "node")
    return site / "openprogram" / "interfaces" / "cli" / "dist" / "index.mjs", node


__all__ = ["FOLDER", "RECORD", "Releases", "own_interpreter", "read_by_children", "running", "terminal_ui"]
