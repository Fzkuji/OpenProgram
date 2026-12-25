"""Files the user opened from outside every project, by their exact paths.

"Open with OpenProgram" in the Explorer menu can name a file that no project
holds. The App shows it, and a message can name it, without making its folder
a project: the file's own path is kept here and is one of
``attachments.readable_roots``. Nothing beside the file becomes readable, and
the agent's own access stays a matter of its permissions.
"""
from __future__ import annotations

from pathlib import Path
import threading

from openprogram.host._platform.filesystem import filesystem_path, read_json_or_none, renamed_by_windows, write_json_atomic

_FILE = "opened-files.json"
#: The newest are kept; an older one opens again from the Explorer.
MAX_FILES = 50
_lock = threading.Lock()


def _store() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / _FILE


def _kept() -> list[str]:
    value = read_json_or_none(_store())
    listed = value.get("files") if isinstance(value, dict) else None
    return [item for item in listed if isinstance(item, str) and item][:MAX_FILES] if isinstance(listed, list) else []


def remember(path: str) -> Path | None:
    """Keep the absolute ``path`` of a file, with its links resolved; ``None`` when it names no file."""
    if not path or not Path(path).is_absolute() or renamed_by_windows(path):
        return None
    try:
        target = Path(path).resolve()
        if not Path(filesystem_path(target)).is_file():
            return None
    except (OSError, ValueError):
        return None
    with _lock:
        known = _kept()
        if known[:1] != [str(target)]:
            write_json_atomic(_store(), {"files": [str(target), *(item for item in known if item != str(target))][:MAX_FILES]},
                              mode=0o600)
    return target


def readable() -> list[Path]:
    """The kept files that are still files: a folder that took the place of one would open all it holds."""
    return [path for path in map(Path, _kept()) if Path(filesystem_path(path)).is_file()]
