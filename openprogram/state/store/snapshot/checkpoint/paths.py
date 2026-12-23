"""Path hashing + directory layout for mutation recovery snapshots.

The backup store mirrors Claude Code's fileHistory.ts in spirit: keep
original copies of files BEFORE an agent's first edit in a given turn,
keyed by ``(turn_id, original_path)``. Restoring a turn means walking
its directory and copying each backup back to its original location.

Layout::

    ~/.openprogram/conversations/<name of the id>/file-undo/
    └── <turn_id>/
        ├── manifest.json     # { backup_basename → original_abs_path }
        ├── <hash>.<version>   # immutable before image
        └── <hash>.after.<version>  # immutable after image

``<hash>`` is a short content-addressed-ish basename derived from the
original path (we want backups to be readable when humans poke around,
not collision-free across paths). Legacy unsuffixed blobs remain readable. Referenced versions are retained
until their turn is pruned; files are never overwritten in place.
The manifest is the source of truth
for "which backup belongs to which path".

Beside the turn directories sit ``checkpoints/`` and ``blobs/`` (one recovery
point per prompt, see ``prompt_checkpoints``). What became of a rewind is in the
record of the conversation (``operations``).
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from openprogram.host._platform.filesystem import deep_directory


def session_backup_root(session_dir: Path) -> Path:
    """What files were before the conversation changed them: beside its record, so it goes where the record goes.

    A session id, a turn id and a versioned blob name together pass Windows'
    260 characters below an ordinary home folder.
    """
    return deep_directory(Path(session_dir) / "file-undo")


def turn_backup_dir(session_dir: Path, turn_id: str) -> Path:
    """Per-turn directory under the session backup root."""
    return session_backup_root(session_dir) / turn_id


def turn_manifest_path(session_dir: Path, turn_id: str) -> Path:
    return turn_backup_dir(session_dir, turn_id) / "manifest.json"


def path_basename(original_path: str) -> str:
    """Stable basename for a backup file derived from its original path.

    Uses the last 12 chars of an sha1 plus the original filename tail
    for human readability — so when someone runs ``ls`` they can guess
    what each backup was for without needing the manifest.
    """
    h = hashlib.sha1(original_path.encode("utf-8")).hexdigest()[:12]
    tail = Path(original_path).name.replace("/", "_")[:40] or "file"
    return f"{h}_{tail}"
