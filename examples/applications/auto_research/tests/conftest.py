"""Ensure direct pytest runs mirror `openprogram programs check` package resolution and call-site roots."""

from __future__ import annotations

from pathlib import Path
import sys

from openprogram.programs.host_api import add_program_root

_PACKAGE_DIR = Path(__file__).resolve().parents[1]
_APPLICATIONS_DIR = str(_PACKAGE_DIR.parent)
if _APPLICATIONS_DIR not in sys.path:
    sys.path.insert(0, _APPLICATIONS_DIR)

add_program_root(_PACKAGE_DIR)
