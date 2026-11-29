"""Profile-scoped persistence for tool profiles and Functions UI metadata."""
from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from openprogram.state import paths
from openprogram.host._platform.filesystem import replace_file

logger = logging.getLogger(__name__)


FUNCTIONS_META = "functions_meta.json"
PROGRAMS_META = "programs_meta.json"


def _state_path(filename: str) -> Path:
    return paths.get_state_dir() / filename


def _read_meta_object(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        logger.warning("ignoring damaged meta file %s", path)
        return None
    if not isinstance(data, dict):
        logger.warning("ignoring damaged meta file %s", path)
        return None
    return data


def load_meta(filename: str, default: dict[str, Any]) -> dict[str, Any]:
    """Read profile state, or ``default`` when there is none."""
    state = _state_path(filename)
    if state.is_file():
        return _read_meta_object(state) or {}
    return default


def save_meta(filename: str, data: dict[str, Any]) -> None:
    path = _state_path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        replace_file(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_functions_meta(default: dict[str, Any]) -> dict[str, Any]:
    return load_meta(FUNCTIONS_META, default)


def save_functions_meta(data: dict[str, Any]) -> None:
    save_meta(FUNCTIONS_META, data)


def load_programs_meta(default: dict[str, Any]) -> dict[str, Any]:
    return load_meta(PROGRAMS_META, default)


def save_programs_meta(data: dict[str, Any]) -> None:
    save_meta(PROGRAMS_META, data)
