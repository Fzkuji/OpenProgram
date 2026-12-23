"""What the Versions page and its notices read from the version store.

Everything here reads files the launcher, the capture script and the controller
already write, so it holds for a version the worker did not start itself:
the pointer, ``version.json``, ``unapplied/<stamp>/manifest.json`` and the
guard's lines in ``recovery.log``.

Two small files are written here, both under ``<root>``. ``version-numbers.json``
gives each version its number and the name the owner sees, once, so neither
changes or is reused when older versions are deleted. An official version is
named by its release (``1.6.0``); one made here on top of it by the release and a
three-digit count (``1.6.0.001``). ``notices-seen.json``
remembers which notices were shown, so each is shown once.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any

from openprogram.host._platform import runtime_layout as paths
from . import pointer as pointers
from . import store as sealed
from openprogram.host._platform.runtime_layout import Layout
from openprogram.host._platform import filesystem
from openprogram.host._platform.process_ownership import run_with_deadline

NUMBERS_FILE = "version-numbers.json"
SEEN_FILE = "notices-seen.json"
UNAPPLIED_DIRECTORY = "unapplied"
NOTICE_WINDOW_SECONDS = 7 * 86400
_SEEN_LIMIT = 200
_LOG_TAIL_BYTES = 256 * 1024
_RELEASE = re.compile(r"\d+\.\d+\.\d+(?:\.\d+)?")
_GUARD_LINE = re.compile(r"^(\S+) launcher: moved from (\S+) to (\S+): (.*)$")
# A move during probation belongs to an update, which reports it in its own conversation.
_UPDATE_OWNED = "probation"


def _timestamp(text: Any, pattern: str) -> float | None:
    try:
        return datetime.strptime(str(text), pattern).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def is_official(manifest: dict) -> bool:
    """Built from a release as published: the installer's own, or an update with none of the owner's commits."""
    official = manifest.get("official")
    return manifest.get("built_by") == "release" or (
        isinstance(official, dict) and official.get("commit") == manifest.get("commit"))


def _release(manifest: dict) -> str | None:
    """The release a version's code reports, from its manifest."""
    for text in (manifest.get("release"), manifest.get("built_by"), manifest.get("summary")):
        found = _RELEASE.search(str(text or ""))
        if found:
            return found[0]
    return None


def names(layout: Layout, *, manifests: list[dict] | None = None) -> dict[str, str]:
    """Each sealed version's name, handing out new ones oldest first."""
    found = sealed.list_versions(layout) if manifests is None else manifests
    recorded = filesystem.read_json_or_none(layout.root / NUMBERS_FILE)
    recorded = recorded if isinstance(recorded, dict) else {}
    known = {key: value for key, value in dict(recorded.get("names") or {}).items() if isinstance(value, str)}
    counts = {key: value for key, value in dict(recorded.get("local_counts") or {}).items() if type(value) is int}
    by_id = {str(item["id"]): item for item in found}
    changed = False
    for manifest in sorted(found, key=lambda item: str(item["id"])):
        identifier = str(manifest["id"])
        if identifier in known:
            continue
        parent = by_id.get(str(manifest.get("parent") or ""))
        release = _release(manifest) or (_release(parent) if parent else None)
        if release is None:
            continue  # Named by its number instead.
        if is_official(manifest):
            known[identifier] = release
        else:
            counts[release] = counts.get(release, 0) + 1
            known[identifier] = f"{release}.{counts[release]:03d}"
        changed = True
    if changed:
        try:
            filesystem.write_json_atomic(layout.root / NUMBERS_FILE, {**recorded, "names": known, "local_counts": counts}, trailing_newline=True)
        except OSError:
            pass  # The names still hold for this read; the next read writes them.
    return known


def numbers(layout: Layout, *, manifests: list[dict] | None = None) -> dict[str, int]:
    """Each sealed version's number, handing out new ones oldest first."""
    found = sealed.list_versions(layout) if manifests is None else manifests
    recorded = filesystem.read_json_or_none(layout.root / NUMBERS_FILE)
    known = dict(recorded.get("numbers") or {}) if isinstance(recorded, dict) else {}
    known = {key: value for key, value in known.items() if type(value) is int and value > 0}
    following = recorded.get("next") if isinstance(recorded, dict) else None
    following = max(following if type(following) is int else 1, max(known.values(), default=0) + 1)
    changed = False
    for manifest in sorted(found, key=lambda item: str(item["id"])):
        identifier = str(manifest["id"])
        if identifier not in known:
            # The build stamps a number; the shell's list shows that same one.
            stamped = manifest.get("number")
            if type(stamped) is int and stamped > 0 and stamped not in known.values():
                known[identifier], following, changed = stamped, max(following, stamped + 1), True
            else:
                known[identifier], following, changed = following, following + 1, True
    if changed:
        try:
            kept = recorded if isinstance(recorded, dict) else {}
            filesystem.write_json_atomic(layout.root / NUMBERS_FILE, {**kept, "next": following, "numbers": known}, trailing_newline=True)
        except OSError:
            pass  # The numbers still hold for this read; the next read writes them.
    return known


def version_label(layout: Layout, version_id: str) -> str | None:
    name = names(layout).get(version_id)
    if name is not None:
        return name
    number = numbers(layout).get(version_id)
    return None if number is None else f"Version {number}"


def current_label(layout: Layout) -> str | None:
    try:
        return version_label(layout, pointers.read(layout).version)
    except (pointers.PointerError, OSError):
        return None


def guard_moves(layout: Layout) -> list[dict[str, Any]]:
    """The launcher's returns to a working version, oldest first."""
    try:
        with open(layout.recovery_log, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(stream.tell() - _LOG_TAIL_BYTES, 0))
            text = stream.read().decode("utf-8", "replace")
    except OSError:
        return []
    moves = []
    for line in text.splitlines():
        matched = _GUARD_LINE.match(line)
        if matched is None:
            continue
        at = _timestamp(matched[1], "%Y-%m-%dT%H:%M:%SZ")
        if at is not None:
            moves.append({"line": line, "at": at, "from": matched[2], "to": matched[3], "reason": matched[4]})
    return moves


def unapplied(layout: Layout) -> list[dict[str, Any]]:
    """Direct edits set aside by the capture script, newest first."""
    directory = layout.root / UNAPPLIED_DIRECTORY
    if not directory.is_dir():
        return []
    found = []
    for entry in directory.iterdir():
        manifest = filesystem.read_json_or_none(entry / "manifest.json")
        if not isinstance(manifest, dict) or not paths.valid_id(entry.name):
            continue
        files = sum(len(manifest.get(key) or ()) for key in ("changed", "added", "removed"))
        found.append({
            "stamp": entry.name,
            "files": files,
            "found_at": _timestamp(entry.name, "%Y%m%dT%H%M%S%fZ"),
            "path": str(entry),
            "version": manifest.get("version"),
        })
    return sorted(found, key=lambda item: item["stamp"], reverse=True)


def _kept(layout: Layout, manifests: list[dict], pointer: pointers.Pointer) -> list[dict]:
    """Versions that ran as a good version; a failed candidate is not one to go back to."""
    committed = sealed.committed_versions(layout)
    if committed is None:
        return manifests
    named = {pointer.version, pointer.last_good, pointer.previous_good}
    return [item for item in manifests if item["id"] in committed or item["id"] in named]


_local_line_lock = threading.Lock()
_local_line_cache: dict[str, tuple[tuple[Any, ...], set[str] | None]] = {}


def _git_dir(repo: Path) -> Path | None:
    dot_git = repo / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("gitdir:"):
                raw = line.split(":", 1)[1].strip()
                target = Path(raw)
                return target if target.is_absolute() else (repo / target).resolve()
    if (repo / "refs").is_dir():
        return repo
    return None


def _local_line_stamp(repo: Path) -> tuple[Any, ...]:
    git_dir = _git_dir(repo)
    if git_dir is None:
        return ("no-git",)
    ref_file = git_dir / "refs" / "heads" / "local"
    try:
        ref_text: str | None = ref_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        ref_text = None
    packed = git_dir / "packed-refs"
    try:
        st = packed.stat()
        packed_stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        packed_stamp = None
    return (str(git_dir), ref_text, packed_stamp)


def _on_local_line(layout: Layout) -> set[str] | None:
    """Every commit of the code in use; ``None`` when the repository cannot say."""
    repo_key = str(layout.repo)
    stamp = _local_line_stamp(layout.repo)
    with _local_line_lock:
        cached = _local_line_cache.get(repo_key)
        if cached is not None and cached[0] == stamp:
            return set(cached[1]) if cached[1] is not None else None
    try:
        result = run_with_deadline(["git", "-C", str(layout.repo), "rev-list", "refs/heads/local"],
                                   encoding="utf-8", errors="replace", text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    commits = set(result.stdout.split()) if result.returncode == 0 else None
    with _local_line_lock:
        _local_line_cache[repo_key] = (stamp, set(commits) if commits is not None else None)
    return commits


def read(layout: Layout) -> dict[str, Any]:
    """The whole Versions page."""
    pointer = pointers.read(layout)
    manifests = sealed.list_versions(layout)
    number = numbers(layout, manifests=manifests)
    name = names(layout, manifests=manifests)
    kept = _kept(layout, manifests, pointer)
    in_use = _on_local_line(layout)
    fallback = (pointer.fallback() or ("",))[0]
    moves = [move for move in guard_moves(layout) if move["to"] == pointer.version]
    latest = moves[-1] if moves and time.time() - moves[-1]["at"] < NOTICE_WINDOW_SECONDS else None
    try:
        since = layout.pointer.stat().st_mtime
    except OSError:
        since = None
    return {
        "managed": True,
        "current": {
            "id": pointer.version,
            "number": number.get(pointer.version),
            "name": name.get(pointer.version),
            "since": since,
            "on_probation": bool(pointer.probation),
            "returned_from": None if latest is None else {
                "id": latest["from"], "number": number.get(latest["from"]), "name": name.get(latest["from"]),
                "at": latest["at"],
            },
        },
        "fallback": None if not fallback else {"id": fallback, "number": number.get(fallback), "name": name.get(fallback)},
        "versions": [
            {
                "id": item["id"],
                "number": number.get(str(item["id"])),
                "name": name.get(str(item["id"])),
                # Made here on top of a release; the page lists these only when asked.
                "local": not is_official(item),
                "summary": str(item.get("summary") or "").split("\n", 1)[0],
                "built_at": _timestamp(item.get("built_at"), "%Y-%m-%dT%H:%M:%SZ"),
                "commit": item.get("commit"),
                "current": item["id"] == pointer.version,
                # After a go-back a later version's commit is no longer in the code to undo.
                "can_undo_change": bool(item.get("commit") and item.get("parent")
                                        and (in_use is None or item["commit"] in in_use)),
            }
            for item in kept
        ],
        "unapplied": [{key: entry[key] for key in ("stamp", "files", "found_at")} for entry in unapplied(layout)],
    }


def find_version(layout: Layout, version_id: str) -> dict | None:
    if not paths.valid_id(version_id):
        return None
    try:
        return sealed.read_manifest(layout, version_id)
    except sealed.SealError:
        return None


def find_unapplied(layout: Layout, stamp: str) -> dict[str, Any] | None:
    return next((entry for entry in unapplied(layout) if entry["stamp"] == stamp), None)


def _seen(layout: Layout) -> list[str]:
    recorded = filesystem.read_json_or_none(layout.root / SEEN_FILE)
    return [value for value in recorded if isinstance(value, str)] if isinstance(recorded, list) else []


def acknowledge(layout: Layout, identifiers: list[str]) -> None:
    """Remember notices as shown."""
    merged = [*_seen(layout), *(value for value in identifiers if isinstance(value, str))]
    filesystem.write_json_atomic(layout.root / SEEN_FILE, list(dict.fromkeys(merged))[-_SEEN_LIMIT:], trailing_newline=True)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _rolled_back(store: Any, number: dict[str, int], since: float, name: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Updates that returned to the previous version; each says why in its conversation."""
    from ..control.projection import _exists, _records
    from ..types import UpdatePhase, SelfUpdateError

    try:
        if not _exists(store):
            return []
        with store._locked(read_only=True):
            records = _records(store)
    except (SelfUpdateError, OSError, ValueError):
        return []
    notices = []
    for record in records:
        if record.state.phase is not UpdatePhase.ROLLED_BACK or record.state.updated_at < since:
            continue
        candidate = getattr(record.request, "candidate_version", None) or record.state.detail.get("candidate_version")
        notices.append({
            "id": f"rolled_back:{record.request.update_id}",
            "kind": "returned",
            "at": record.state.updated_at,
            "number": number.get(candidate) if candidate else None,
            "name": (name or {}).get(candidate) if candidate else None,
            # An official release was asked for outside any conversation.
            "session_id": None if getattr(record.request, "kind", "") == "official" else record.request.session_id,
        })
    return notices


def pending_notices(layout: Layout, store: Any, *, now: float | None = None) -> list[dict[str, Any]]:
    """Notices not yet shown, oldest first."""
    moment = time.time() if now is None else now
    since = moment - NOTICE_WINDOW_SECONDS
    manifests = sealed.list_versions(layout)
    number = numbers(layout, manifests=manifests)
    name = names(layout, manifests=manifests)
    notices = _rolled_back(store, number, since, name)
    for move in guard_moves(layout):
        if move["at"] >= since and _UPDATE_OWNED not in move["reason"]:
            notices.append({
                "id": f"returned:{_digest(move['line'])}",
                "kind": "returned",
                "at": move["at"],
                "number": number.get(move["from"]),
                "name": name.get(move["from"]),
                "session_id": None,
            })
    for entry in unapplied(layout):
        if entry["found_at"] is not None and entry["found_at"] >= since:
            notices.append({
                "id": f"direct_edits:{entry['stamp']}",
                "kind": "direct_edits",
                "at": entry["found_at"],
                "files": entry["files"],
            })
    seen = set(_seen(layout))
    return sorted((notice for notice in notices if notice["id"] not in seen), key=lambda notice: notice["at"])


__all__ = [
    "NOTICE_WINDOW_SECONDS", "acknowledge", "current_label", "find_unapplied", "find_version",
    "guard_moves", "is_official", "names", "numbers", "pending_notices", "read", "unapplied", "version_label",
]
