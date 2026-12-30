"""The Library shared between OpenPrograms: this one's skills told, another's taken in.

After yetone/magpie ``internal/library/borrow.go`` (``Shared``, ``Borrow``,
``UseRemoteLibrary``) and ``internal/provider/remote_library.go`` (MIT
License, Copyright (c) yetone): skills managed on one computer, not on
every computer that uses it.

* :func:`shared` is this OpenProgram's Library as another reads it at
  ``GET /gateway/openprogram/library``: the user's own skills
  (``~/.openprogram/skills``), each with its files, base64 in JSON, under
  :data:`MAX_SHARED` in all. A skill taken in from another OpenProgram is
  not passed on, as magpie's borrowed sets aren't.
* :func:`take` keeps a remote's Library here, while its provider's
  ``library`` switch is on (``remote_openprogram.use_library``): its skills
  in ``~/.openprogram/cache/openprogram-remotes/<id>/``, a skill source of
  their own between plugins and the user's (``loader._source_dirs``). The
  user's own skill of the same name wins and is reported as kept as
  theirs (magpie's ``Kept``). A skill with a name Windows cannot store is
  left out there and reported. Each read replaces the whole folder; a
  Library that didn't change since (its ETag) isn't sent again.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import secrets
from pathlib import Path, PurePosixPath
from typing import Any

from openprogram.host._platform.filesystem import deep_directory, name_kept_by_windows

_log = logging.getLogger(__name__)

#: The most of a Library told to another OpenProgram (magpie keeps its
#: shared skills under 24 MiB).
MAX_SHARED = 24 << 20
#: Folders and files of a skill that aren't shared.
_SKIPPED = {"__pycache__", ".git", ".DS_Store", "node_modules"}


def remotes_dir() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "cache" / "openprogram-remotes"


def taken_dirs() -> list[tuple[str, Path]]:
    """``(provider id, folder)`` of each remote whose Library is taken in."""
    root = remotes_dir()
    try:
        return sorted((entry.name, entry) for entry in root.iterdir()
                      if entry.is_dir() and not entry.name.startswith("."))
    except OSError:
        return []


def _files(folder: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for current, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in _SKIPPED and not d.startswith("."))
        for file_name in sorted(names):
            if file_name in _SKIPPED:
                continue
            path = Path(current) / file_name
            if path.is_symlink() or not path.is_file():
                continue
            out[path.relative_to(folder).as_posix()] = base64.b64encode(path.read_bytes()).decode("ascii")
    return out


def shared() -> dict[str, Any]:
    """``{"skills": [{"name", "description", "files"}], "skipped": [...]}``:
    the user's own skills, as many as fit :data:`MAX_SHARED`."""
    from .loader import list_skills, user_dir
    root = user_dir()
    skills, skipped, size = [], [], 0
    for skill in list_skills():
        if skill.source != "user":
            continue
        folder = Path(skill.path).parent
        try:
            files = _files(deep_directory(folder))
        except OSError:
            skipped.append(skill.name)
            continue
        weight = sum(len(v) for v in files.values())
        if size + weight > MAX_SHARED:
            skipped.append(skill.name)
            continue
        size += weight
        try:
            name = folder.relative_to(root).as_posix()
        except ValueError:
            name = skill.name
        skills.append({"name": name, "description": skill.description, "files": files})
    return {"skills": skills, "skipped": skipped}


def _safe(rel: str) -> PurePosixPath:
    path = PurePosixPath(rel)
    if not rel or path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"{rel!r} is not a path inside a skill")
    return path


def _stored(path: PurePosixPath) -> PurePosixPath | None:
    """``path`` as this system stores and opens it, ``None`` where it cannot.

    The other system's rules decide what the names hold: on Windows a
    backslash or a colon in one would name a file outside the skill.
    """
    names = [name_kept_by_windows(part) for part in path.parts]
    return None if None in names else PurePosixPath(*names)


def take(provider_id: str, remote_name: str, body: bytes, *, force: bool = False) -> dict[str, Any]:
    """Keep the Library ``body`` the remote ``provider_id`` (named
    ``remote_name``) shares, in place of what was taken in of it before;
    ``{"added", "kept", "left_out", "blocked"}``, the last being skills
    refused by static security scanning. Raises ``ValueError`` for a body
    that isn't one."""
    del remote_name  # its skills are named by their folders, as there
    data = json.loads(body or b"null")
    if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
        raise ValueError("not a Library")
    from .loader import skill_text, user_dir
    from openprogram.state.safeguards.skill_scanner import (
        compute_skill_directory_sha256,
        evaluate_scan_policy,
        get_install_scan_policy,
        record_scan_override,
        scan_directory,
    )

    root = deep_directory(remotes_dir())  # another system's file names may pass MAX_PATH here
    target = root / provider_id
    stage = root / f".{provider_id}.{secrets.token_hex(6)}"
    own = deep_directory(user_dir())
    added, kept, left_out, blocked = [], [], [], []
    forced_overrides: dict[str, tuple[Any, ...]] = {}
    folders: set[str] = set()
    scan_policy = get_install_scan_policy()
    src_label = f"openprogram:{provider_id}"
    try:
        for skill in data["skills"]:
            if not isinstance(skill, dict) or not isinstance(skill.get("files"), dict):
                continue
            told = _safe(str(skill.get("name") or ""))
            name = _stored(told)
            files = [(_stored(_safe(str(rel))), encoded) for rel, encoded in skill["files"].items()]
            # Two names of the other system can be one folder on Windows.
            folder = os.path.normcase(name.as_posix()) if name else ""
            if name is None or any(rel is None for rel, _ in files) or (os.name == "nt" and folder in folders):
                left_out.append(told.as_posix())
                continue
            folders.add(folder)
            skill_stage = stage / name
            for rel, encoded in files:
                path = skill_stage / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(base64.b64decode(str(encoded), validate=True))
            if scan_policy != "off":
                report = scan_directory(skill_stage, trust_tier=src_label)
                allowed, _detail = evaluate_scan_policy(
                    report,
                    kind="skill",
                    subject=f"{src_label}:{name.as_posix()}",
                    policy=scan_policy,
                    force=force,
                )
                if not allowed:
                    shutil.rmtree(skill_stage, ignore_errors=True)
                    blocked.append(name.as_posix())
                    continue
                if report.verdict == "block" and force:
                    forced_overrides[name.as_posix()] = report.blocking_findings
            if (own / name / "SKILL.md").exists():
                kept.append(name.as_posix())  # the user's own of that name wins
            added.append(name.as_posix())
        stage.mkdir(parents=True, exist_ok=True)
        old = None
        if target.exists():
            old = target.with_name(f".{provider_id}.old.{secrets.token_hex(6)}")
            target.rename(old)
        stage.rename(target)
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)
        try:
            from openprogram.state.safeguards.extension_supply_chain import get_extension_supply_chain_store

            pin_store = get_extension_supply_chain_store()
            for skill_name in set(added):
                skill_md = target / Path(*_safe(skill_name).parts) / "SKILL.md"
                if skill_md.is_file() and not skill_md.is_symlink():
                    sha = hashlib.sha256(skill_text(skill_md).encode("utf-8")).hexdigest()
                    pin_store.record_pin("skill", f"{src_label}:{skill_name}", sha, source=src_label)
                    if skill_name in forced_overrides:
                        dir_digest = compute_skill_directory_sha256(skill_md.parent, skip_nested_skills=True)
                        record_scan_override(
                            "skill",
                            f"{src_label}:{skill_name}",
                            dir_digest,
                            reason="remote_library_force_override",
                            findings=forced_overrides[skill_name],
                        )
        except Exception:
            _log.warning("failed recording supply-chain pins for remote library %s", provider_id, exc_info=True)
    except (ValueError, TypeError) as exc:
        shutil.rmtree(stage, ignore_errors=True)
        raise ValueError(str(exc)) from exc
    except OSError:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    _changed()
    return {
        "added": sorted(set(added) - set(kept)),
        "kept": sorted(kept),
        "left_out": sorted(left_out),
        "blocked": sorted(blocked),
    }


def drop(provider_id: str) -> None:
    """Take out what was taken in of a remote no longer read."""
    target = deep_directory(remotes_dir()) / provider_id
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
        _changed()


def _changed() -> None:
    from .loader import _roots_changed
    try:
        _roots_changed()
    except Exception:  # noqa: BLE001 - the watcher looks again on its own
        _log.debug("the skill folders' watcher was not told", exc_info=True)


def install() -> None:
    """Hand the models layer the way to take a remote's Library in
    (``remote_openprogram.take_library``)."""
    from openprogram.models.gateway import remote_openprogram
    remote_openprogram.take_library = take
    remote_openprogram.drop_library = drop
