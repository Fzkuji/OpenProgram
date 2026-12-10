"""Turn-context helpers used by trusted file-mutating tools."""
from __future__ import annotations

import logging
import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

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
        relative = target.relative_to(root)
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
                row.get("path") == abs_path and int(row.get("mutation_sequence") or 0) > after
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


def _read_regular_nofollow(fp: Path, st: os.stat_result) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(fp, flags)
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


def _scan_bash_workdir_meta(
    workdir: str | Path,
    *,
    max_files: int = 4096,
    max_total_bytes: int = 4 * 1024 * 1024,
    read_contents: bool = True,
) -> tuple[dict[str, tuple[int, int, str, bytes | None]], bool]:
    root = Path(workdir)
    if not root.is_dir():
        return {}, False
    try:
        root_real = root.resolve()
    except OSError:
        return {}, False
    snapshot: dict[str, tuple[int, int, str, bytes | None]] = {}
    total_bytes = 0
    truncated = False
    for cur_dir, dirnames, filenames in os.walk(root_real, followlinks=False):
        rel_parts = Path(cur_dir).relative_to(root_real).parts
        if len(rel_parts) >= 4:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _BASH_SKIP_DIRS and not (Path(cur_dir) / d).is_symlink()
            )
        for fname in sorted(filenames):
            if len(snapshot) >= max_files:
                truncated = True
                return snapshot, truncated
            fp = Path(cur_dir) / fname
            if fp.is_symlink():
                continue
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                continue
            size = int(st.st_size)
            if size > _BASH_MAX_FILE_BYTES:
                continue
            mode_str = f"{stat.S_IMODE(st.st_mode):04o}"
            payload: bytes | None = None
            if read_contents and (total_bytes + size) <= max_total_bytes:
                payload = _read_regular_nofollow(fp, st)
                if payload is None:
                    continue
                total_bytes += len(payload)
            snapshot[str(fp)] = (int(st.st_mtime_ns), size, mode_str, payload)
    return snapshot, truncated


def _scan_bash_workdir(
    workdir: str | Path,
    *,
    max_files: int = 4096,
    max_total_bytes: int = 4 * 1024 * 1024,
    read_contents: bool = True,
) -> dict[str, tuple[int, int, bytes | None]]:
    files_meta, _trunc = _scan_bash_workdir_meta(
        workdir,
        max_files=max_files,
        max_total_bytes=max_total_bytes,
        read_contents=read_contents,
    )
    return {k: (v[0], v[1], v[3]) for k, v in files_meta.items()}


def prepare_bash_checkpoint(
    workdir: str | Path | None,
    *,
    max_files: int = 4096,
    max_total_bytes: int = 4 * 1024 * 1024,
) -> dict[str, Any] | None:
    """Capture bounded pre-bash file bytes when an active session turn can record rewind history."""
    if not workdir or os.environ.get("OPENPROGRAM_BASH_CHECKPOINT", "1").strip() == "0":
        return None
    try:
        from openprogram.state.store import _current_turn_id, _store

        if _checkpoint_owner.get() is None and (_store.get() is None or not _current_turn_id.get()):
            return None
        files_meta, truncated = _scan_bash_workdir_meta(
            workdir,
            max_files=max_files,
            max_total_bytes=max_total_bytes,
            read_contents=True,
        )
        return {
            "workdir": str(Path(workdir).resolve()),
            "files": files_meta,
            "truncated": truncated,
        }
    except Exception:
        _log.debug("prepare_bash_checkpoint skipped", exc_info=True)
        return None


def record_bash_mutations(workdir: str | Path | None, pre_state: dict[str, Any] | None) -> list[str]:
    """Detect files created/modified/deleted by bash and persist exact rewind entries."""
    if not pre_state or not workdir:
        return []
    recorded: list[str] = []
    try:
        after_meta, after_truncated = _scan_bash_workdir_meta(workdir, read_contents=False)
        before_files: dict[str, Any] = pre_state.get("files") or {}
        before_truncated = bool(pre_state.get("truncated"))
        all_paths = sorted(set(before_files) | set(after_meta))
        mutations: list[tuple[str, bytes | None, bytes | None, str]] = []
        after_bytes_total = 0
        max_after_bytes = 4 * 1024 * 1024
        for fpath in all_paths:
            b_ent = before_files.get(fpath)
            a_ent = after_meta.get(fpath)
            b_mode = b_ent[2] if (b_ent is not None and len(b_ent) >= 4) else "0644"
            b_bytes = b_ent[3] if (b_ent is not None and len(b_ent) >= 4) else (b_ent[2] if b_ent is not None else None)
            if b_ent is not None and a_ent is not None:
                if (b_ent[0], b_ent[1]) == (a_ent[0], a_ent[1]):
                    continue
                if b_bytes is None:
                    continue
                if after_bytes_total + a_ent[1] > max_after_bytes:
                    continue
                try:
                    st = os.lstat(fpath)
                except OSError:
                    continue
                a_bytes = _read_regular_nofollow(Path(fpath), st)
                if a_bytes is None:
                    continue
                if a_bytes == b_bytes:
                    continue
                after_bytes_total += len(a_bytes)
                mutations.append((fpath, b_bytes, a_bytes, b_mode))
            elif b_ent is None and a_ent is not None:
                if before_truncated:
                    # Do not treat a pre-existing file beyond cap as newly created.
                    continue
                if after_bytes_total + a_ent[1] > max_after_bytes:
                    continue
                try:
                    st = os.lstat(fpath)
                except OSError:
                    continue
                a_bytes = _read_regular_nofollow(Path(fpath), st)
                if a_bytes is None:
                    continue
                after_bytes_total += len(a_bytes)
                mutations.append((fpath, None, a_bytes, "0644"))
            elif b_ent is not None and a_ent is None and b_bytes is not None:
                if after_truncated and Path(fpath).exists():
                    continue
                mutations.append((fpath, b_bytes, None, b_mode))
        if not mutations:
            return []
        with _locked_checkpoint() as active:
            if active is None:
                return []
            store, turn_id, shim = active
            follows = _prompt_lineage(shim)
            checkpoints = PromptCheckpoints(store.session_dir)
            for fpath, b_bytes, a_bytes, b_mode in mutations[:64]:
                try:
                    if b_bytes is None:
                        snap = {"kind": "absent", "captured_sequence": current_mutation_sequence()}
                    else:
                        digest = checkpoints.store_bytes_blob(b_bytes)
                        snap = {
                            "kind": "regular",
                            "digest": f"sha256:{digest}",
                            "mode": b_mode or "0644",
                            "size": len(b_bytes),
                            "captured_sequence": current_mutation_sequence(),
                        }
                    checkpoints.track_snapshot(
                        fpath,
                        snap,
                        turn_id=turn_id,
                        written_since=_written_by_another_prompt(store, fpath, follows),
                    )
                    store.record_external_mutation(
                        turn_id,
                        fpath,
                        before_bytes=b_bytes,
                        after_bytes=a_bytes,
                        is_mesh=False,
                        operation="bash",
                        project_locator=_project_locator(shim, fpath),
                    )
                    recorded.append(fpath)
                except Exception:
                    _log.debug("bash mutation record skipped for %s", fpath, exc_info=True)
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
