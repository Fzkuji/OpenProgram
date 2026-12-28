"""What switching from one sealed version to another has to restart.

The answer comes from comparing the files of the two versions. The version
number and the build's own marks differ in every release and decide nothing.
Each level includes what the levels before it do:

* ``pages``: only files the worker reads from disk (the Web export, the
  documentation, the terminal UI). The running worker serves them from the new
  version, and open pages change over by themselves.
* ``outer``: code of the outer layers (Programs, extensions, operations,
  interfaces). The worker starts again; the App window stays.
* ``core``: code every conversation runs through, the dependencies, or a
  migration of the stores. The worker starts again as well, at a moment the
  owner chooses.
* ``app``: the App's own code. The App starts again.

The development instance's deploy decides by the same rules
(:func:`between_releases`, ``operations/self_update/control/dev_release.py``).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import csv
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re

from openprogram.host._platform import filesystem
from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform.dev_releases import Releases
from openprogram.host._platform.runtime_layout import Layout

from . import sharing, store

LEVELS = ("pages", "outer", "core", "app")
OUTER_LAYERS = frozenset({"programs", "extensions", "operations", "interfaces"})
_RELEASE_INFO = re.compile(r"(?<=/)openprogram-[^/]+\.dist-info(?=/)")
_DIST_INFO = "openprogram.dist-info/"
_ENTRY_POINTS = _DIST_INFO + "entry_points.txt"
_FRONTEND = "interfaces/server/_frontend/"
_TERMINAL = "interfaces/cli/dist/"
_SIDECAR = "openprogram-tailnet"


@dataclass(frozen=True)
class Impact:
    """The level of a switch, and the parts that differ."""

    level: str
    parts: tuple[str, ...]

    @property
    def restarts_worker(self) -> bool:
        """Whether any Python code or the base differs, whatever else does."""
        return any(part not in ("web", "docs", "terminal", "app") for part in self.parts)

    @property
    def restarts_app(self) -> bool:
        return self.level == "app"

    @property
    def small(self) -> bool:
        """Whether it may be put in place by itself as soon as nothing is running."""
        return self.level in ("pages", "outer")

    def to_dict(self) -> dict:
        return {"level": self.level, "parts": list(self.parts), "restarts_worker": self.restarts_worker,
                "restarts_app": self.restarts_app, "small": self.small}


def _part(relative: str, site: str) -> tuple[str, str] | None:
    """``(part, level)`` of one sealed file; ``None`` when a difference in it means nothing."""
    if relative.startswith("desktop/"):
        return "app", "app"
    if not relative.startswith(site):
        # The environment's own files name the version they are in; what they run is the base.
        return None if relative.startswith("venv/") else ("sidecar", "core")
    inside = relative[len(site):]
    # What an install records about itself names the release; the requirements come with the base.
    if inside == _ENTRY_POINTS:
        return "entry points", "core"
    if "__pycache__" in PurePosixPath(inside).parts or inside.startswith(_DIST_INFO) or inside == "pyproject.toml":
        return None
    if not inside.startswith("openprogram/"):
        return "packages", "core"
    inside = inside[len("openprogram/"):]
    if inside.startswith(_FRONTEND):
        part = inside[len(_FRONTEND):].split("/", 1)[0]
        return {"docs": "docs", "tui": "terminal", "cli": "terminal"}.get(part, "web"), "pages"
    if inside.startswith(_TERMINAL):
        return "terminal", "pages"  # A command reads it when it opens the terminal UI, never the worker.
    if inside in ("_build_revision.txt", "README.md"):
        return None
    layer = inside.split("/", 1)[0]
    return (layer, "outer") if layer in OUTER_LAYERS else (layer, "core")


def _same(one: Path, other: Path) -> bool:
    one, other = (Path(filesystem.filesystem_path(path)) for path in (one, other))
    try:
        first, second = os.lstat(one), os.lstat(other)
        if os.path.islink(one) or os.path.islink(other):
            return os.path.islink(one) and os.path.islink(other) and os.readlink(one) == os.readlink(other)
        if first.st_size != second.st_size:
            return False
        return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino) or sharing.same_files(one, other)
    except OSError:
        return False


def _files(layout: Layout, version: str) -> dict[str, Path]:
    """Every file the version runs with, by its path without the release number in it.

    A program in ``bin/`` is the version's own or, without one, its base's.
    """
    folder = layout.version(version)
    shared = layout.base(str(store.read_manifest(layout, version)["base"])) / "bin"
    found = {f"bin/{path.name}": path for path in shared.glob(f"{_SIDECAR}*") if path.is_file()}
    for name in store.read_files_tsv(folder):
        found[_RELEASE_INFO.sub(_DIST_INFO[:-1], name)] = folder / name
    return found


def _differences(layout: Layout, running: str, candidate: str, wanted) -> set[tuple[str, str]]:
    new = layout.version(candidate)
    base = str(store.read_manifest(layout, candidate)["base"])
    site = paths.site_packages(new, base).relative_to(new).as_posix() + "/"
    return _parts(_files(layout, running), _files(layout, candidate), site, _same, wanted)


def _parts(before: dict, after: dict, site: str, same: Callable, wanted: Callable) -> set[tuple[str, str]]:
    """The parts of which a file was added, taken away or is not the ``same``."""
    found: set[tuple[str, str]] = set()
    for name in before.keys() | after.keys():
        part = _part(name, site)
        if part is None or part in found or not wanted(part):
            continue
        if name not in before or name not in after or not same(before[name], after[name]):
            found.add(part)
    return found


def _impact(found: set[tuple[str, str]]) -> Impact:
    level = max((level for _part_name, level in found), key=LEVELS.index, default="pages")
    return Impact(level, tuple(sorted({part for part, _level in found})))


def between(layout: Layout, running: str, candidate: str, *, shell: str | None = None) -> Impact:
    """What replacing ``running`` by ``candidate`` restarts.

    ``shell`` is the version whose App code an open App has loaded; with no
    App open its code decides nothing. A version that cannot be compared
    restarts everything.
    """
    try:
        found = _differences(layout, running, candidate, lambda part: part[1] != "app")
        old, new = (store.read_manifest(layout, name) for name in (running, candidate))
        if old["base"] != new["base"]:
            found.add(("packages", "core"))
        if store.destructive_migration(old, new):
            found.add(("migration", "core"))
        if shell is not None and shell != candidate:
            found |= _differences(layout, shell, candidate, lambda part: part[1] == "app")
    except (OSError, ValueError, KeyError, store.SealError):
        return Impact("app" if shell is not None else "core", ("unknown",))
    return _impact(found)


def installed_hashes(site: Path) -> dict[str, str]:
    """The files of the ``openprogram`` package in ``site`` with the hashes its installer recorded."""
    record = next(iter(sorted(site.glob("openprogram-*.dist-info/RECORD"))), None)
    if record is None:
        raise FileNotFoundError(f"no installed openprogram in {site}")
    with open(record, encoding="utf-8", newline="") as stream:
        # A command in ``bin/`` names its interpreter's folder; what it starts is an entry point.
        return {row[0]: row[1] for row in csv.reader(stream) if len(row) > 1 and not row[0].startswith("..")}


#: What a development release has outside the ``openprogram`` package: the key of
#: its record that identifies it, and the part a difference in it counts as.
_RECORDED = {"dependencies": ("packages", "core"), "sidecar": ("sidecar", "core"), "helper": ("helper", "core")}


def between_releases(releases: Releases, running: str | None, candidate: str, *,
                     others: Iterable[tuple[str, str]] = ()) -> Impact:
    """What replacing one development release by another restarts.

    ``others`` are ``(part, level)`` pairs that differ outside the releases:
    the App shell. A release that cannot be compared restarts the Worker.
    """
    found = set(others)
    try:
        if running is None:
            raise ValueError("the running Worker names no release")
        before, after = ({_RELEASE_INFO.sub(_DIST_INFO[:-1], "/" + name)[1:]: value
                          for name, value in installed_hashes(releases.site_packages(name_)).items()}
                         for name_ in (running, candidate))
        found |= _parts(before, after, "", lambda one, other: one == other, lambda _part_: True)
        old, new = releases.record(running), releases.record(candidate)
        # An empty value is an unknown one: the checkout held changes that Git does not.
        found |= {part for key, part in _RECORDED.items() if not new.get(key) or old.get(key) != new[key]}
    except (OSError, ValueError, KeyError, csv.Error):
        found.add(("unknown", "core"))
    return _impact(found)


__all__ = ["Impact", "LEVELS", "OUTER_LAYERS", "between", "between_releases", "installed_hashes"]
