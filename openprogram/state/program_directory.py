"""The user's Programs directory, resolved without importing the registry.

Every Program the user adds lives in ``<state>/programs/`` (``~/.openprogram/
programs/`` for the default profile, ``~/.openprogram-<profile>/programs/``
for a named one)::

    programs/
      <name>/          a program source directory: a Python package with
                       PROGRAM_ENTRIES (its own Git repository), an
                       application directory with application.json, or both
      catalog.json     applications recorded by source directory, with their
                       enabled / hidden / display_title settings
      .runtime/        what the application runtime keeps: data/, runs/,
                       environments/, state.sqlite and the copied versions/
                       of older installs
      .removed/        directories set aside by ``openprogram programs
                       uninstall``

Names that start with ``.`` or ``_`` and plain files are never Programs.
Nothing a user installs lives inside the ``openprogram`` source tree.

This module sits outside ``openprogram.programs`` because importing that
package loads every Program.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from openprogram.host._platform.filesystem import is_directory_link

logger = logging.getLogger(__name__)

DIRECTORY = "programs"
CATALOG_FILE = "catalog.json"
RUNTIME_DIR = ".runtime"
REMOVED_DIR = ".removed"
PACKAGE_MARKER = "__init__.py"
APPLICATION_MARKER = "application.json"


def _state_dir() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir())


def programs_root(state_dir: str | os.PathLike | None = None) -> Path:
    """``<state>/programs``: the user's program source directories."""
    return Path(state_dir or _state_dir()) / DIRECTORY


def catalog_path(state_dir: str | os.PathLike | None = None) -> Path:
    """The application catalog, ``<state>/programs/catalog.json``."""
    return programs_root(state_dir) / CATALOG_FILE


def runtime_root(state_dir: str | os.PathLike | None = None) -> Path:
    """Where the application runtime keeps data, runs and environments."""
    return programs_root(state_dir) / RUNTIME_DIR


def removed_root(state_dir: str | os.PathLike | None = None) -> Path:
    return programs_root(state_dir) / REMOVED_DIR


def program_kinds(directory: Path) -> list[str]:
    """``package`` and/or ``application``: what a source directory holds."""
    kinds = []
    if (directory / PACKAGE_MARKER).is_file():
        kinds.append("package")
    if (directory / APPLICATION_MARKER).is_file():
        kinds.append("application")
    return kinds


def program_dirs(root: Path | None = None) -> dict[str, Path]:
    """Every program source directory directly under ``root``, by name.

    A directory is one when it holds ``__init__.py`` or
    ``application.json``. Hidden and underscored names, links to a
    folder (Windows junctions included) and files are skipped.
    """
    root = root or programs_root()
    found: dict[str, Path] = {}
    if not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        if child.name.startswith((".", "_")) or is_directory_link(child) or not child.is_dir():
            continue
        if program_kinds(child):
            found[child.name] = child
    return found
