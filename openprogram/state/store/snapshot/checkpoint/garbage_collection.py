"""Retention for the session file-recovery tree.

Per-turn directories and prompt checkpoints are capped separately. Directories
that hold intents, their locks, checkpoints and blobs are not turn directories
and never count against or fall under the turn cap. Turn ids removed here are
listed in ``evicted-turns.json`` so a plan can say the backup is gone.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from . import manifest
from .paths import session_backup_root
from .prompt_checkpoints import BLOB_DIRECTORY, CHECKPOINT_DIRECTORY, PromptCheckpoints


MAX_TURNS = 100
MAX_CHECKPOINTS = 100
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_EVICTED_HISTORY = 2000
EVICTED_FILE = "evicted-turns.json"
_NOT_TURN_DIRECTORIES = {"intents", "intent-locks", CHECKPOINT_DIRECTORY, BLOB_DIRECTORY}
_TERMINAL_INTENTS = {"committed", "rolled_back", "recovery_required", "aborted"}


def _dir_bytes(path: Path) -> int:
    total = 0
    try:
        for entry in path.rglob("*"):
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


def _collect_open_intent_turns(path: Path, turns: set[str]) -> None:
    try:
        intent = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(intent, dict) or intent.get("status") in _TERMINAL_INTENTS:
        return
    tid = intent.get("turn_id")
    if tid:
        turns.add(str(tid))
    for item in intent.get("turn_ids") or ():
        if item:
            turns.add(str(item))
    for action in intent.get("actions") or ():
        if not isinstance(action, dict):
            continue
        atid = action.get("turn_id")
        if atid:
            turns.add(str(atid))
        for item in action.get("turn_ids") or ():
            if item:
                turns.add(str(item))


def _open_intent_turns(root: Path) -> set[str]:
    turns: set[str] = set()
    if not root.exists():
        return turns
    intents_dir = root / "intents"
    if intents_dir.is_dir():
        for path in intents_dir.glob("*.json"):
            _collect_open_intent_turns(path, turns)
    for path in root.glob("*/intents/*.json"):
        _collect_open_intent_turns(path, turns)
    return turns


def turn_directories(root: Path) -> list[Path]:
    return [
        path for path in root.iterdir()
        if path.is_dir() and path.name not in _NOT_TURN_DIRECTORIES
    ]


def evicted_turns(session_dir: Path) -> set[str]:
    path = session_backup_root(Path(session_dir)) / EVICTED_FILE
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(item) for item in value} if isinstance(value, list) else set()


def evict_old(
    session_dir: Path,
    max_turns: int = MAX_TURNS,
    max_checkpoints: int = MAX_CHECKPOINTS,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> int:
    """Remove the oldest turn directories and checkpoints beyond count or byte caps.

    Returns the count of turn directories removed.
    """
    root = session_backup_root(Path(session_dir))
    if not root.exists():
        return 0
    removed = _evict_turns(root, session_dir, max_turns, max_total_bytes=max_total_bytes)
    _evict_checkpoints(session_dir, max_checkpoints, max_total_bytes=max_total_bytes)
    return removed


def _evict_turns(
    root: Path,
    session_dir: Path,
    max_turns: int,
    *,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> int:
    checkpoints = PromptCheckpoints(Path(session_dir))
    with checkpoints._lock():
        directories = turn_directories(root)
        if not directories:
            return 0
        open_turns = _open_intent_turns(root)
        dated: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for path in directories:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            size = _dir_bytes(path)
            total_bytes += size
            dated.append((mtime, size, path))
        if len(dated) <= max_turns and total_bytes <= max_total_bytes:
            return 0
        dated.sort(key=lambda item: item[0])
        evicted = evicted_turns(session_dir)
        remaining = len(dated)
        count = 0
        for _mtime, size, directory in dated:
            if remaining <= max_turns and total_bytes <= max_total_bytes:
                break
            if directory.name in open_turns:
                continue
            try:
                shutil.rmtree(directory)
            except OSError:
                continue
            evicted.add(directory.name)
            remaining -= 1
            total_bytes -= size
            count += 1
        if count:
            trimmed = sorted(evicted)[-MAX_EVICTED_HISTORY:]
            manifest.save(root / EVICTED_FILE, trimmed)
        return count


def _evict_checkpoints(
    session_dir: Path,
    max_checkpoints: int,
    *,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> None:
    checkpoints = PromptCheckpoints(Path(session_dir))
    with checkpoints._lock():
        rows = checkpoints.all()
        if not rows:
            return
        drop = max(0, len(rows) - max_checkpoints)
        for row in rows[:drop]:
            checkpoints._path(str(row["user_msg_id"])).unlink(missing_ok=True)
        kept = rows[drop:]
        if max_total_bytes >= 0 and len(kept) > 1 and checkpoints.blobs.exists():
            blob_total = _dir_bytes(checkpoints.blobs)
            while blob_total > max_total_bytes and len(kept) > 1:
                oldest = kept.pop(0)
                checkpoints._path(str(oldest["user_msg_id"])).unlink(missing_ok=True)
                _sweep_blobs(checkpoints, kept)
                blob_total = _dir_bytes(checkpoints.blobs)
                drop += 1
        if drop:
            _sweep_blobs(checkpoints, kept)


def _sweep_blobs(checkpoints: PromptCheckpoints, kept: list[dict]) -> None:
    referenced = {
        str(entry.get("digest") or "").removeprefix("sha256:")
        for row in kept
        for entry in (row.get("files") or {}).values()
        if entry.get("kind") == "regular"
    }
    referenced |= _blobs_in_open_intents(checkpoints.root / "intents")
    if not checkpoints.blobs.exists():
        return
    for blob in checkpoints.blobs.iterdir():
        if blob.name not in referenced and not blob.name.startswith("."):
            blob.unlink(missing_ok=True)


def _blobs_in_open_intents(directory: Path) -> set[str]:
    names: set[str] = set()
    if not directory.exists():
        return names
    for path in directory.glob("*.json"):
        try:
            intent = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if intent.get("status") in _TERMINAL_INTENTS:
            continue
        for action in intent.get("actions") or []:
            for side in ("target", "rollback", "expected_current"):
                blob = (action.get(side) or {}).get("blob_path")
                if blob:
                    names.add(Path(str(blob)).name)
    return names
