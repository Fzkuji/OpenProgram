"""Moved to :mod:`openprogram.interfaces.app`; this module keeps older imports working."""
from __future__ import annotations

from openprogram.interfaces.app import App, CommandArgumentError, CommandEntry

__all__ = ["App", "CommandArgumentError", "CommandEntry"]
