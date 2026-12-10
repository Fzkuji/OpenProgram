"""Owner application registrations, separate from callable Program sources."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any
import uuid

try:
    import orjson as _orjson
except ImportError:
    _orjson = None

from openprogram.state import paths, program_directory
from openprogram.host._platform.filesystem import replace_file

_lock = threading.Lock()
_read_cache_lock = threading.Lock()
_read_cache: tuple[tuple[str, int, int, int], bytes] | None = None


def _json_loads(raw: bytes) -> Any:
    if _orjson is not None:
        try:
            return _orjson.loads(raw)
        except ValueError:
            pass
    return json.loads(raw.decode("utf-8"))


def path() -> Path:
    return program_directory.catalog_path()


def _read() -> list[dict]:
    global _read_cache
    target = path()
    try:
        st = target.stat()
    except FileNotFoundError:
        return []
    sig = (str(target), st.st_mtime_ns, st.st_size, st.st_ino)
    with _read_cache_lock:
        cached = _read_cache
        if cached is not None and cached[0] == sig:
            return _json_loads(cached[1])
    raw = target.read_bytes()
    document = _json_loads(raw)
    if not isinstance(document, dict) or document.get('version') != 1:
        raise ValueError('invalid application catalog version')
    rows = document.get('applications')
    if not isinstance(rows, list):
        raise ValueError('invalid application catalog')
    identities = set()
    for row in rows:
        definition = row.get('application') if isinstance(row, dict) else None
        app_id = definition.get('id') if isinstance(definition, dict) else None
        if not isinstance(app_id, str) or not app_id or app_id in identities:
            raise ValueError('invalid or duplicate application registration')
        identities.add(app_id)
    serialized = (
        _orjson.dumps(rows) if _orjson is not None
        else json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    with _read_cache_lock:
        _read_cache = (sig, serialized)
    return rows


def write(rows: list[dict]) -> None:
    """Write while update holds the catalog lock; publish atomically."""
    global _read_cache
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps({'version': 1, 'applications': rows}, indent=2), encoding="utf-8")
        replace_file(temporary, target)
        with _read_cache_lock:
            _read_cache = None
    finally:
        temporary.unlink(missing_ok=True)
    from openprogram.host._platform.changes import signal
    signal("applications")


def update(mutate):
    """Run ``mutate`` on the catalog rows under the catalog lock."""
    from openprogram.state.private_files import _private_file_lock
    with _lock, _private_file_lock(path(), root=paths.get_state_dir()):
        return mutate(_read())


def read() -> list[dict]:
    """Read catalog rows without taking the write lock (atomic replace_file guarantees consistency)."""
    return _read()
