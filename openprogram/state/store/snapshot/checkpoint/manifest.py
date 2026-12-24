"""Atomic persistence for one turn's exact file-mutation receipts."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from openprogram.host._platform.filesystem import replace_file


def _empty() -> dict:
    return {"version": 2, "backed_at": 0.0, "files": {}}


class ManifestCorruptionError(ValueError):
    """Existing history cannot be interpreted without discarding evidence."""


_LOCATOR_KEYS = {
    "project_id", "path", "recorded_root", "directory_identity",
    "location_revision",
}


def _valid_locator(locator: object) -> bool:
    if not isinstance(locator, dict) or set(locator) != _LOCATOR_KEYS:
        return False
    return (
        isinstance(locator["project_id"], str) and bool(locator["project_id"])
        and isinstance(locator["path"], str) and bool(locator["path"])
        and not Path(locator["path"]).is_absolute()
        and all(part not in {"", ".", ".."} for part in Path(locator["path"]).parts)
        and isinstance(locator["recorded_root"], str)
        and bool(locator["recorded_root"])
        and Path(locator["recorded_root"]).is_absolute()
        and isinstance(locator["directory_identity"], str)
        and isinstance(locator["location_revision"], int)
        and not isinstance(locator["location_revision"], bool)
        and locator["location_revision"] >= 0
    )


def _valid_entry(entry: object, version: int) -> bool:
    if (not isinstance(entry, dict) or not isinstance(entry.get("path"), str)
            or not entry["path"] or not isinstance(entry.get("pre_existing"), bool)):
        return False
    if version == 1 and "status" not in entry:
        return True  # Legacy before-only records have no commit state.
    if entry.get("status") not in {"prepared", "committed", "aborted"}:
        return False
    if "pending" in entry and not isinstance(entry["pending"], bool):
        return False
    if "project_locator" in entry and not _valid_locator(entry["project_locator"]):
        return False
    before, after = entry.get("before"), entry.get("after")
    if not _valid_state(before):
        return False
    if after is None:
        return entry["status"] != "committed"
    return _valid_state(after)


def _valid_state(state: object) -> bool:
    if not isinstance(state, dict) or state.get("kind") not in {
        "regular", "absent", "mesh_file", "mesh_absent",
        "unavailable", "symlink", "directory", "special",
    }:
        return False
    # Older before-only snapshots can lack a digest or explicit blob_ref.
    # Such records remain readable; restore preflight determines exactness.
    ref = state.get("blob_ref")
    if ref is not None and (not isinstance(ref, str) or not ref
                            or Path(ref).name != ref or ref in {".", ".."}):
        return False
    return "digest" not in state or isinstance(state["digest"], str)


def load(manifest_path: Path) -> dict:
    """Only a missing manifest is empty; unreadable history is never replaced."""
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ManifestCorruptionError(f"Cannot read mutation history: {manifest_path}") from exc
    if (not isinstance(data, dict) or not isinstance(data.get("files"), dict)
            or data.get("version", 1) not in (1, 2)
            or any(not _valid_entry(entry, data.get("version", 1))
                   for entry in data["files"].values())):
        raise ManifestCorruptionError(f"Invalid or unsupported mutation history: {manifest_path}")
    data.setdefault("version", 1)
    data.setdefault("backed_at", 0.0)
    return data


def save(manifest_path: Path, value: dict) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_name(f".{manifest_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp, manifest_path)
        if os.name != "nt":
            directory = os.open(manifest_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def record_prepared(
    manifest_path: Path,
    backup_basename: str,
    original_path: str,
    *,
    pre_existing: bool,
    before: dict,
    recoverability: str = "exact",
    unavailable_reason: str | None = None,
    project_locator: dict | None = None,
    first_sequence: int | None = None,
    recorded_by: str | None = None,
) -> None:
    """Persist the first pre-turn image before a trusted mutator writes.

    ``first_sequence`` is the workspace sequence at which the turn's first
    write to the path starts; ``mutation_sequence`` follows its newest one.
    """
    value = load(manifest_path)
    files = value.setdefault("files", {})
    existing = files.get(backup_basename)
    if existing and existing.get("status") != "aborted":
        return
    entry = {
        "path": original_path,
        "pre_existing": bool(pre_existing),
        "status": "prepared",
        "operation": None,
        "before": before,
        "after": None,
        "stats": None,
        "diff_state": "pending",
        "recoverability": recoverability,
        "unavailable_reason": unavailable_reason,
        "prepared_at": time.time(),
        "committed_at": None,
    }
    if first_sequence:
        entry["first_sequence"] = int(first_sequence)
    if recorded_by:
        entry["recorded_by"] = recorded_by
    if project_locator is not None:
        if not _valid_locator(project_locator):
            raise ValueError("invalid project locator")
        entry["project_locator"] = dict(project_locator)
    files[backup_basename] = entry
    value["version"] = 2
    if not value.get("backed_at"):
        value["backed_at"] = time.time()
    save(manifest_path, value)


def commit(
    manifest_path: Path,
    backup_basename: str,
    *,
    operation: str,
    after: dict,
    stats: dict,
    diff_state: str,
    mutation_sequence: int,
    recoverability: str | None = None,
    workspace_root: str | None = None,
    moved_from: str | None = None,
    moved_in: bool = False,
    folder_modes: dict[str, str] | None = None,
    found: dict | None = None,
) -> None:
    value = load(manifest_path)
    entry = value.get("files", {}).get(backup_basename)
    if not entry:
        raise KeyError(f"no prepared mutation for {backup_basename}")
    pass_through(entry, found)
    entry.pop("pending", None)
    entry.update({
        "status": "committed",
        "operation": operation,
        "after": after,
        "stats": stats,
        "diff_state": diff_state,
        "mutation_sequence": mutation_sequence,
        "committed_at": time.time(),
    })
    if recoverability:
        entry["recoverability"] = recoverability
    if workspace_root:
        entry["workspace_root"] = workspace_root
    if moved_from:
        entry["moved_from"] = moved_from
    if moved_in:
        entry["moved_in"] = True
    if folder_modes:
        # What the folders were first is nearest to the state before the turn.
        entry["folder_modes"] = {**folder_modes, **(entry.get("folder_modes") or {})}
    value["version"] = 2
    save(manifest_path, value)


def content_key(state: dict | None) -> str | None:
    """The digest of a recorded state that has content; an empty file has none to lose."""
    state = state or {}
    return state.get("digest") if state.get("kind") == "regular" and state.get("size") != 0 else None


def pass_through(entry: dict, found: dict | None) -> None:
    """Note the contents that the next ``after`` of an entry replaces.

    An entry keeps one before and one after. ``between`` lists what the file
    held after the turn's first write until its last one, each with the
    workspace ``sequence`` at which it was seen last: what a write left, and
    what the next one ``found``.
    """
    left = {**(entry.get("after") or {}), "sequence": entry.get("mutation_sequence")}
    # A pending entry has its after there already.
    for state in (found,) if entry.get("pending") else (left, found):
        if (key := content_key(state)) is None:
            continue
        between = entry.setdefault("between", [])
        if between and between[-1]["digest"] == key:
            between.pop()
        between.append({name: state.get(name) for name in ("kind", "digest", "size", "sequence")})


def contents_after_first_write(entry: dict) -> list[dict]:
    """What the file held since the turn first wrote it, oldest first, each with its workspace ``sequence``."""
    # Records from before ``between`` hold only what the newest write found.
    return [*(entry.get("between") or ([entry["found"]] if entry.get("found") else [])),
            {**(entry.get("after") or {}), "sequence": entry.get("mutation_sequence")}]


def abort(manifest_path: Path, backup_basename: str, error: str | None = None) -> None:
    value = load(manifest_path)
    entry = value.get("files", {}).get(backup_basename)
    if not entry:
        return
    if entry.get("status") == "committed":
        # A writer error may follow a partial write, or another interrupted
        # attempt. Only a successful commit can resolve that uncertainty.
        return
    entry["status"] = "aborted"
    entry["error"] = error
    save(manifest_path, value)


def record(
    manifest_path: Path,
    backup_basename: str,
    original_path: str,
    pre_existing: bool,
) -> None:
    """Compatibility entry point for legacy callers and old fixtures."""
    record_prepared(
        manifest_path,
        backup_basename,
        original_path,
        pre_existing=pre_existing,
        before={"kind": "regular" if pre_existing else "absent"},
    )


def has(manifest_path: Path, backup_basename: str) -> bool:
    entry = load(manifest_path).get("files", {}).get(backup_basename)
    return bool(entry and entry.get("status") != "aborted")


def entries(manifest_path: Path) -> list[tuple[str, dict]]:
    return list(load(manifest_path).get("files", {}).items())


def mark_pending(manifest_path: Path, backup_basename: str, found: dict | None = None) -> None:
    """Retain the published receipt while a subsequent attempt is unfinished.

    ``found`` is what this attempt starts from; ``before`` stays what the turn started from.
    """
    value = load(manifest_path)
    entry = value["files"][backup_basename]
    held = list(entry.get("between") or [])
    pass_through(entry, found)
    if not entry.get("pending") or held != (entry.get("between") or []):
        entry["pending"] = True
        save(manifest_path, value)


def take_back(manifest_path: Path, backup_basename: str, was: dict | None, left: dict) -> bool:
    """Give an entry the state ``was`` from before an attempt that ``left`` it as it is; ``None`` stands for no entry.

    An entry that something else has changed since then stays.
    """
    value = load(manifest_path)
    if value["files"].get(backup_basename) != left or was == left:
        return False
    if was is None:
        del value["files"][backup_basename]
    else:
        value["files"][backup_basename] = was
    save(manifest_path, value)
    return True


def mark_observed(manifest_path: Path, backup_basename: str) -> None:
    """Say that part of what the entry records was not written by the turn's tools."""
    value = load(manifest_path)
    entry = value["files"][backup_basename]
    if entry.get("recoverability") == "exact":
        entry["recoverability"] = "observed"
        save(manifest_path, value)
