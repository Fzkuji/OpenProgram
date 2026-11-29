"""Owner application registrations, separate from callable Program sources."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import uuid

from openprogram.state import paths, program_directory
from openprogram.host._platform.filesystem import replace_file

_lock = threading.Lock()


def path() -> Path:
    return program_directory.catalog_path()


def _read() -> list[dict]:
    target = path()
    if not target.exists():
        return []
    document = json.loads(target.read_text(encoding="utf-8"))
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
    return rows


def write(rows: list[dict]) -> None:
    """Write while update holds the catalog lock; publish atomically."""
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps({'version': 1, 'applications': rows}, indent=2), encoding="utf-8")
        replace_file(temporary, target)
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
    return update(lambda rows: rows)
