"""Turn-context helpers used by trusted file-mutating tools."""
from __future__ import annotations

import logging
import os
import stat
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, NamedTuple

from openprogram.host._platform.filesystem import (
    deep_directory, filesystem_path, is_link_metadata, plain_path, resolved_path, under,
)

from .paths import names_one_file, recorded_path
from .prompt_checkpoints import PromptCheckpoints, current_mutation_sequence, writers_after
from .store import CheckpointStore

_log = logging.getLogger(__name__)


# Graph isolation does not transfer ownership of the user turn's file edits.
_checkpoint_owner = ContextVar("checkpoint_owner", default=None)


@contextmanager
def _locked_checkpoint():
    from openprogram.state.store import _current_turn_id, _store
    from openprogram.state.store.session.files.session_lock import session_interprocess_lock

    shim = _store.get()
    turn_id = _current_turn_id.get()
    if _checkpoint_owner.get() is not None:
        shim, turn_id = _checkpoint_owner.get()
    if shim is None or not turn_id:
        yield None
        return
    with session_interprocess_lock(
        shim.session_id,
        root=shim.store.root_path if getattr(shim.store, "_explicit_root", False)
        else None,
    ):
        yield CheckpointStore(shim.store._session_dir(shim.session_id)), turn_id, shim


def _project_locator(shim, abs_path: str) -> dict | None:
    """Bind only to a registered project whose authoritative root owns path."""
    from openprogram.state.store.project import project_for_session
    from openprogram.state.store.project.location import bound_execution_state

    from openprogram.state.store.project.project_store import folder_is_here

    project = project_for_session(shim.session_id)
    if project is None or not getattr(project, "id", "") or not getattr(project, "path", ""):
        return None
    if not folder_is_here(project) or bound_execution_state(project) is not None:
        return None
    root = Path(str(project.path)).expanduser()
    try:
        root = Path(os.path.normpath(os.path.abspath(root)))
        target = Path(os.path.normpath(os.path.abspath(abs_path)))
        relative = Path(recorded_path(str(target))).relative_to(recorded_path(str(root)))
        resolved_root = root.resolve()
        resolved_target = target.resolve(strict=False)
        resolved_target.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    if not root.is_dir() or not relative.parts:
        return None
    return {
        "project_id": str(project.id),
        "path": relative.as_posix(),
        "recorded_root": str(root),
        "directory_identity": str(getattr(project, "directory_identity", "") or ""),
        "location_revision": int(getattr(project, "location_revision", 0) or 0),
    }


def _register(shim, turn_id: str, *, propagate: bool) -> None:
    try:
        from openprogram.state.store.document_history import DocumentHistory
        DocumentHistory().register_model_turn(
            shim.session_id, turn_id, session_store=shim.store,
        )
    except Exception:
        if propagate:
            raise


def _prompt_lineage(shim):
    """``follows(prompt, earlier)``: whether a prompt comes after another on one line."""
    def follows(prompt: str, earlier: str) -> bool:
        try:
            line = shim.store.get_branch(shim.session_id, prompt)
        except Exception:
            return False
        return any(message.get("id") == earlier for message in line[:-1])
    return follows


def _written_by_another_prompt(store: CheckpointStore, abs_path: str, follows=None):
    """Whether a turn of another prompt wrote the path after a checkpoint read it.

    Two branches run turns at once, so a file a checkpoint read when its
    prompt arrived may be edited by the other branch before this prompt's turn
    first edits it. Turns no checkpoint names are not counted. Neither are
    those of a prompt that comes after this one on its own line
    (``follows(prompt, earlier)``): a rewind to this prompt takes their work
    back too, so what the checkpoint read before them is the state to keep.
    """
    def check(owner: dict, others: list[dict], entry: dict) -> bool:
        since = int(entry.get("captured_sequence") or 0)
        session = store.session_dir.name
        if not any(writer == session for writer, _ in writers_after(abs_path, since)):
            return False

        def wrote(turn_ids, after: int) -> bool:
            return any(
                names_one_file(str(row.get("path") or ""), abs_path) and int(row.get("mutation_sequence") or 0) > after
                for turn in turn_ids for row in store.list_file_history(turn)
            )

        # Once this prompt's own turns have written the file, what the
        # checkpoint holds is the state from before them.
        if wrote(owner.get("turn_ids") or [], -1):
            return False
        mine = str(owner.get("user_msg_id"))
        return any(
            wrote(row.get("turn_ids") or [], since)
            and not (follows and follows(str(row.get("user_msg_id")), mine))
            for row in others
        )
    return check


def _track_for_prompt(
    store: CheckpointStore, abs_path: str, content_src: str | None, turn_id: str | None = None,
    follows=None,
) -> None:
    try:
        PromptCheckpoints(store.session_dir).track(
            abs_path, content_src, turn_id=turn_id,
            written_since=_written_by_another_prompt(store, abs_path, follows),
        )
    except Exception:
        _log.warning("prompt checkpoint did not track %s", abs_path, exc_info=True)


def capture_prompt_checkpoint(
    store, session_id: str, user_msg_id: str, turn_id: str | None = None,
) -> bool:
    """Record a prompt's recovery point and the turn it starts. Failure never reaches the turn."""
    try:
        PromptCheckpoints(store._session_dir(session_id)).capture(user_msg_id, turn_id)
        return True
    except Exception:
        _log.warning("prompt checkpoint failed for %s", session_id, exc_info=True)
        return False


def join_prompt_checkpoint(
    store, session_id: str, turn_id: str, *, spawned: bool = False,
    spawned_by: str | None = None, ancestors=None,
) -> str | None:
    """Attach a turn that has no checkpoint of its own to the one it belongs to.

    A sub-agent's turn (``spawned``) joins the turn that spawned it, named by
    ``spawned_by`` or found in the calling context. Any other turn joins the
    nearest earlier prompt on its branch; ``ancestors`` returns message ids,
    nearest first. Returns the prompt's id, if there is one.
    """
    try:
        checkpoints = PromptCheckpoints(store._session_dir(session_id))
        if not checkpoints.ids():
            return None
        candidates: list[str] = []
        if spawned:
            from openprogram.state.store import _current_turn_id

            owner = _checkpoint_owner.get()
            ambient = owner[1] if owner is not None else _current_turn_id.get()
            candidates = [turn for turn in (spawned_by, ambient) if turn and turn != turn_id]
        return checkpoints.bind_turn(turn_id, candidates) or (
            checkpoints.bind_turn(turn_id, ancestors()) if ancestors else None
        )
    except Exception:
        _log.warning("prompt checkpoint not joined for %s", session_id, exc_info=True)
        return None


def checkpoint_before_edit(abs_path: str, content_src: str | None = None) -> bool:
    """Persist a prepared receipt before a trusted mutator writes."""
    if not abs_path or not os.path.isabs(abs_path):
        return False
    abs_path = recorded_path(abs_path)
    with _locked_checkpoint() as active:
        if active is None:
            return False
        store, turn_id, shim = active
        _track_for_prompt(store, abs_path, content_src, turn_id, _prompt_lineage(shim))
        store.backup_before_edit(
            turn_id, abs_path, content_src=content_src,
            project_locator=_project_locator(shim, abs_path),
        )
        _register(shim, turn_id, propagate=True)
        return True


def checkpoint_after_edit(abs_path: str, operation: str | None = None) -> bool:
    """Commit a prepared receipt after the filesystem mutation succeeds."""
    if not abs_path or not os.path.isabs(abs_path):
        return False
    abs_path = recorded_path(abs_path)
    with _locked_checkpoint() as active:
        if active is None:
            return False
        store, turn_id, shim = active
        store.commit_after_edit(turn_id, abs_path, operation=operation)
        _register(shim, turn_id, propagate=True)
        return True


def checkpoint_abort_edit(abs_path: str, error: str | None = None) -> None:
    if not abs_path:
        return
    abs_path = recorded_path(abs_path)
    with _locked_checkpoint() as active:
        if active is None:
            return
        store, turn_id, shim = active
        store.abort_edit(turn_id, abs_path, error)
        _register(shim, turn_id, propagate=False)


_BASH_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".file-recovery", "dist", "build",
})
_BASH_MAX_FILE_BYTES = 512 * 1024
_BASH_MAX_FILES = 4096
_BASH_MAX_CONTENT_BYTES = 4 * 1024 * 1024
_BASH_MAX_RECORDED = 64


#: Windows' attributes ``OFFLINE`` and ``RECALL_ON_DATA_ACCESS``: the content is
#: not on this computer, and reading it makes OneDrive or the like download it.
_NOT_HERE = 0x1000 | 0x400000


def _read_regular_nofollow(fp: Path, st: os.stat_result) -> bytes | None:
    if getattr(st, "st_file_attributes", 0) & _NOT_HERE:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(filesystem_path(fp), flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_nlink != 1
            or fst.st_dev != st.st_dev
            or fst.st_ino != st.st_ino
            or fst.st_size > _BASH_MAX_FILE_BYTES
        ):
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _BASH_MAX_FILE_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _scan_root(workdir: str | Path, real: str) -> str:
    """The folder a shell scan names files under; ``real`` is ``workdir`` with links resolved.

    Links are resolved, because a rewind refuses a path that goes through one.
    Windows also resolves a mapped or substituted drive to what it stands for;
    a tool names the same file by the drive letter, so the letter is kept.
    """
    if os.name != "nt":
        return real
    given = Path(recorded_path(str(workdir)))
    if given.drive.casefold() == Path(real).drive.casefold():
        return real
    try:
        linked = any(is_link_metadata(os.lstat(filesystem_path(part))) for part in (given, *given.parents))
    except OSError:
        return real
    return real if linked else str(given)


class _SeenFile(NamedTuple):
    signature: tuple[int, int, int, int]
    info: os.stat_result
    content: bytes | None = None

    @property
    def mode(self) -> str:
        return f"{stat.S_IMODE(self.info.st_mode):04o}"


def _entry_stat(entry: os.DirEntry) -> os.stat_result:
    # DirEntry.stat leaves the link count and file id at 0 on Windows.
    return os.lstat(entry.path) if os.name == "nt" else entry.stat(follow_symlinks=False)


def _keeps_program_state(folder: str) -> bool:
    """Whether a folder in the user's home folder belongs to programs, not to the user's work."""
    name = os.path.basename(folder)
    return name.startswith(".") or name in {"Library", "AppData"}


def _scan_bash_workdir(
    workdir: str | Path, *, max_files: int = _BASH_MAX_FILES,
) -> tuple[dict[str, _SeenFile], bool]:
    """Every ordinary file's stat, folders nearest the root first, and whether some were left out.

    A conversation without a project works in the user's home folder. There,
    folders of program state are not opened: other programs write to them all
    the time, they hold credentials, and macOS asks the user before one
    application opens another's data.
    """
    real = resolved_path(workdir)
    root = _scan_root(workdir, real)
    home = os.path.realpath(os.path.expanduser("~"))
    if root != real and under(home, real):
        home = str(Path(root, home[len(real):].lstrip(os.sep)))
    # Spelled so that folders at any depth open on Windows.
    home = str(deep_directory(home))
    seen: dict[str, _SeenFile] = {}
    folders = deque([str(deep_directory(root))])
    opened = 0
    while folders:
        opened += 1
        if opened > max_files:
            return seen, True
        folder = folders.popleft()
        try:
            with os.scandir(folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    # A junction is a folder to Windows; like a link, it is not entered.
                    if entry.is_junction():
                        continue
                    if entry.name not in _BASH_SKIP_DIRS and not (
                        folder == home and _keeps_program_state(entry.path)
                    ):
                        folders.append(entry.path)
                    continue
                info = _entry_stat(entry)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if len(seen) >= max_files:
                return seen, True
            seen[plain_path(entry.path)] = _SeenFile(
                (info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_ino), info,
            )
    return seen, False


def _keep_contents(seen: dict[str, _SeenFile], max_total_bytes: int) -> None:
    """Read files into the scan until the budget is spent, last modified first.

    A command most often changes files that were changed recently.
    """
    left = max_total_bytes
    for path, item in sorted(seen.items(), key=lambda row: row[1].info.st_mtime_ns, reverse=True):
        if item.info.st_size > min(left, _BASH_MAX_FILE_BYTES):
            continue
        content = _read_regular_nofollow(Path(path), item.info)
        if content is not None:
            seen[path] = item._replace(content=content)
            left -= len(content)


def prepare_bash_checkpoint(
    workdir: str | Path | None,
    *,
    max_files: int = _BASH_MAX_FILES,
    max_total_bytes: int = _BASH_MAX_CONTENT_BYTES,
) -> dict[str, Any] | None:
    """Capture bounded pre-bash file bytes when an active session turn can record rewind history."""
    if not workdir or os.environ.get("OPENPROGRAM_BASH_CHECKPOINT", "1").strip() == "0":
        return None
    try:
        from openprogram.state.store import _current_turn_id, _store

        if _checkpoint_owner.get() is None and (_store.get() is None or not _current_turn_id.get()):
            return None
        # Read first: a write by another conversation from here on is later.
        sequence = current_mutation_sequence()
        files, truncated = _scan_bash_workdir(workdir, max_files=max_files)
        _keep_contents(files, max_total_bytes)
        return {"files": files, "truncated": truncated, "sequence": sequence, "max_files": max_files}
    except Exception:
        _log.debug("prepare_bash_checkpoint skipped", exc_info=True)
        return None


def _paired_by_file(
    before: dict[str, _SeenFile], after: dict[str, _SeenFile],
) -> dict[str, _SeenFile]:
    """``before`` with each file under its path in ``after``, also when only its name's case changed."""
    if os.name != "nt":
        return before
    names = {os.path.normcase(path): path for path in after}
    if len(names) < len(after) or len({os.path.normcase(path) for path in before}) < len(before):
        return before  # A folder set to tell names apart by case.
    return {names.get(os.path.normcase(path), path): item for path, item in before.items()}


def _bash_differences(
    before: dict[str, _SeenFile], after: dict[str, _SeenFile], *, truncated: bool,
) -> tuple[list[tuple[str, bytes | None, bytes | None, str, str]], list[str]]:
    """``(changes, paths whose content before or after was not kept)``."""
    changes: list[tuple[str, bytes | None, bytes | None, str, str]] = []
    unsaved: list[str] = []
    left = _BASH_MAX_CONTENT_BYTES
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if old is not None and new is not None:
            if old.signature == new.signature:
                continue
            if old.content is None and old.signature[:2] == new.signature[:2]:
                continue  # Only metadata changed.
        elif truncated and (old is None or os.path.lexists(filesystem_path(path))):
            # Which files a cut scan reaches depends on what else is there.
            continue
        if old is not None and old.content is None:
            unsaved.append(path)
            continue
        content = None
        if new is not None and new.info.st_size <= min(left, _BASH_MAX_FILE_BYTES):
            content = _read_regular_nofollow(Path(path), new.info)
        if new is not None and content is None:
            unsaved.append(path)
            continue
        if old is not None and new is not None and old.content == content:
            continue
        left -= len(content or b"")
        if len(changes) >= _BASH_MAX_RECORDED:
            unsaved.append(path)
            continue
        changes.append((
            path, old.content if old else None, content,
            old.mode if old else "0644", new.mode if new else "0644",
        ))
    return changes, unsaved


def record_bash_mutations(
    workdir: str | Path | None, pre_state: dict[str, Any] | None, *, still_running: bool = False,
) -> list[str]:
    """Record the files that changed while a shell command ran, as ``observed``.

    The scan shows that a file changed, not who changed it: the user, another
    program or the command. A rewind lists these paths and puts them back only
    when asked. ``still_running`` says the command goes on after this scan; its
    later changes are not looked for, because by then other turns and the user
    have written in the same folder.
    """
    if not pre_state or not workdir:
        return []
    recorded: list[str] = []
    try:
        after, after_truncated = _scan_bash_workdir(workdir, max_files=pre_state["max_files"])
        before = _paired_by_file(pre_state["files"], after)
        truncated = bool(pre_state["truncated"] or after_truncated)
        changes, unsaved = _bash_differences(before, after, truncated=truncated)
        reasons = {name for name, holds in (
            ("scan_limit", truncated), ("background", still_running),
        ) if holds}
        if not changes and not unsaved and not reasons:
            return []
        with _locked_checkpoint() as active:
            if active is None:
                return []
            store, turn_id, shim = active
            follows = _prompt_lineage(shim)
            checkpoints = PromptCheckpoints(store.session_dir)
            since = int(pre_state["sequence"])
            session = store.session_dir.name

            def elsewhere(path: str) -> bool:
                """Whether an edit tool of another conversation or turn wrote it meanwhile."""
                writers = {writer for writer, _ in writers_after(path, since)}
                return bool(writers - {session}) or (session in writers and any(
                    row.get("recoverability") != "observed" and names_one_file(str(row.get("path") or ""), path)
                    and int(row.get("mutation_sequence") or 0) > since
                    for prompt in checkpoints.all() for turn in prompt.get("turn_ids") or []
                    if turn != turn_id for row in store.list_file_history(turn)
                ))

            if reasons or unsaved:
                checkpoints.note_shell_gaps(
                    turn_id, reasons, [path for path in unsaved if not elsewhere(path)],
                )
            for path, old, new, old_mode, new_mode in changes:
                try:
                    # The write belongs to the record that edit tool made.
                    if elsewhere(path) or store.explains_change(turn_id, path, old, new, since):
                        continue
                    if old is None:
                        snap = {"kind": "absent", "captured_sequence": since}
                    else:
                        digest = checkpoints.store_bytes_blob(old)
                        snap = {
                            "kind": "regular",
                            "digest": f"sha256:{digest}",
                            "mode": old_mode,
                            "size": len(old),
                            "captured_sequence": since,
                        }
                    checkpoints.track_snapshot(
                        path,
                        snap,
                        turn_id=turn_id,
                        written_since=_written_by_another_prompt(store, path, follows),
                    )
                    store.record_external_mutation(
                        turn_id,
                        path,
                        before_bytes=old,
                        after_bytes=new,
                        before_mode=old_mode,
                        after_mode=new_mode,
                        operation="bash",
                        project_locator=_project_locator(shim, path),
                        observed=True,
                    )
                    recorded.append(path)
                except Exception:
                    _log.debug("bash mutation record skipped for %s", path, exc_info=True)
            if recorded:
                _register(shim, turn_id, propagate=False)
    except Exception:
        _log.debug("record_bash_mutations failed", exc_info=True)
    return recorded


def checkpoint_before_mesh_edit(uri: str, before_bytes: bytes | None) -> bool:
    """Track pre-edit ``mesh://`` file state in PromptCheckpoints before remote write."""
    if not str(uri).startswith("mesh://"):
        return False
    try:
        with _locked_checkpoint() as active:
            if active is None:
                return False
            store, turn_id, shim = active
            follows = _prompt_lineage(shim)
            checkpoints = PromptCheckpoints(store.session_dir)
            seq = current_mutation_sequence()
            if before_bytes is None:
                snap = {"kind": "mesh_absent", "captured_sequence": seq}
            else:
                digest = checkpoints.store_bytes_blob(before_bytes)
                snap = {
                    "kind": "mesh_file",
                    "digest": f"sha256:{digest}",
                    "size": len(before_bytes),
                    "captured_sequence": seq,
                }
            checkpoints.track_snapshot(
                uri,
                snap,
                turn_id=turn_id,
                written_since=_written_by_another_prompt(store, uri, follows),
            )
            return True
    except Exception:
        _log.debug("checkpoint_before_mesh_edit skipped for %s", uri, exc_info=True)
        return False


def checkpoint_after_mesh_edit(
    uri: str,
    *,
    before_bytes: bytes | None,
    after_bytes: bytes | None,
    operation: str = "modify",
) -> bool:
    """Commit remote ``mesh://`` mutation into CheckpointStore for unified rewind recovery."""
    if not str(uri).startswith("mesh://"):
        return False
    try:
        with _locked_checkpoint() as active:
            if active is None:
                return False
            store, turn_id, shim = active
            store.record_external_mutation(
                turn_id,
                uri,
                before_bytes=before_bytes,
                after_bytes=after_bytes,
                is_mesh=True,
                operation=operation,
            )
            _register(shim, turn_id, propagate=False)
            return True
    except Exception:
        _log.debug("checkpoint_after_mesh_edit skipped for %s", uri, exc_info=True)
        return False
