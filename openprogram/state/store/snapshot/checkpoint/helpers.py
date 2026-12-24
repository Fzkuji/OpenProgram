"""Turn-context helpers used by trusted file-mutating tools."""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from . import manifest, workspace_scan
from .paths import names_one_file, recorded_path, turn_manifest_path
from .prompt_checkpoints import PromptCheckpoints, current_mutation_sequence, writers_after
from .store import CheckpointStore, folder_modes, pair_moves
from .workspace_scan import SeenFile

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


_BASH_MAX_RECORDED = 64


def _scan_bash_workdir(
    workdir: str | Path, *, max_files: int = workspace_scan.MAX_FILES,
) -> tuple[dict[str, SeenFile], bool]:
    scan = workspace_scan.workspace(workdir).scan(max_files)
    return scan.files, scan.truncated


def _written_contents(session_dir: Path, turn_id: str) -> dict[str, int]:
    """The digest and size of each content files had since the conversation wrote them, up to this turn."""
    prompt = PromptCheckpoints(session_dir).of_turn(turn_id) or {}
    turns = dict.fromkeys([*(prompt.get("turn_ids") or []), turn_id])
    states = [*(prompt.get("files") or {}).values(), *(
        state for turn in turns for _name, entry in manifest.entries(turn_manifest_path(session_dir, turn))
        for state in manifest.contents_after_first_write(entry))]
    return {digest: int(state.get("size") or 0) for state in states if (digest := manifest.content_key(state))}


def prepare_bash_checkpoint(
    workdir: str | Path | None,
    *,
    max_files: int = workspace_scan.MAX_FILES,
    max_total_bytes: int = workspace_scan.MAX_CONTENT_BYTES,
) -> dict[str, Any] | None:
    """Capture bounded pre-bash file bytes when an active session turn can record rewind history."""
    if not workdir or os.environ.get("OPENPROGRAM_BASH_CHECKPOINT", "1").strip() == "0":
        return None
    try:
        from openprogram.state.store import _current_turn_id, _store

        shim, turn_id = _checkpoint_owner.get() or (_store.get(), _current_turn_id.get())
        if shim is None or not turn_id:
            return None
        # Read first: a write by another conversation from here on is later.
        sequence, started_ns = current_mutation_sequence(), time.time_ns()
        workspace = workspace_scan.workspace(workdir)
        scan = workspace.scan(max_files)
        workspace.keep_contents(scan, max_total_bytes)
        if any(item.content is None for item in scan.files.values()):
            written = _written_contents(shim.store._session_dir(shim.session_id), turn_id)
            workspace.name_contents(scan, set(written.values()), workspace_scan.MAX_DIGEST_BYTES)
        return {"scan": scan, "sequence": sequence, "started_ns": started_ns, "max_files": max_files}
    except Exception:
        _log.debug("prepare_bash_checkpoint skipped", exc_info=True)
        return None


def _paired_by_file(before: workspace_scan.Scan, after: workspace_scan.Scan) -> workspace_scan.Scan:
    """``before`` with each path as ``after`` spells it, also when only the case of a name changed."""
    if os.name != "nt" or before.files.keys() == after.files.keys():
        return before

    def paths(scan: workspace_scan.Scan) -> set[str]:
        found = {*scan.files, *scan.listings}
        for listing in scan.listings.values():
            found.update(listing.files, listing.folders, listing.skipped)
        return found

    now, then = paths(after), paths(before)
    names = {os.path.normcase(path): path for path in now}
    if len(names) < len(now) or len({os.path.normcase(path) for path in then}) < len(then):
        return before  # A folder set to tell names apart by case.
    spelled = {path: names.get(os.path.normcase(path), path) for path in then}
    return before._replace(
        files={spelled[path]: item for path, item in before.files.items()},
        listings={spelled[folder]: listing._replace(**{
            kind: tuple(sorted(spelled[path] for path in getattr(listing, kind)))
            for kind in ("files", "folders", "skipped")
        }) for folder, listing in before.listings.items()},
    )


def _bash_differences(
    before: workspace_scan.Scan, after: workspace_scan.Scan, *,
    from_git: Callable[[dict[str, SeenFile]], dict[str, bytes]] = lambda _files: {},
    learn: Callable[[str, SeenFile, bytes], None] = lambda *_read: None,
) -> tuple[list[tuple[str, bytes | None, bytes | None, str, str]], list[str]]:
    """``(changes, paths whose content before or after was not kept)``.

    ``from_git`` finds the earlier contents of files whose content was not
    kept; ``learn`` is told what was read of a changed file. New files come
    last, so that the earlier contents are recorded before the limit is reached.
    """
    changes: list[tuple[str, bytes | None, bytes | None, str, str]] = []
    unsaved: list[str] = []
    unread: dict[str, tuple[SeenFile, SeenFile | None]] = {}
    created: list[tuple[str, SeenFile]] = []
    left = workspace_scan.MAX_CONTENT_BYTES

    def compare(path: str, old: SeenFile | None, new: SeenFile | None, kept: bytes | None) -> None:
        nonlocal left
        content = None
        if new is not None and new.size <= min(left, workspace_scan.MAX_FILE_BYTES):
            content = workspace_scan.read_seen(path, new)
        if new is not None and content is None:
            unsaved.append(path)
            return
        if content is not None:
            learn(path, new, content)
        if old is not None and new is not None and kept == content:
            return
        left -= len(content or b"")
        if len(changes) >= _BASH_MAX_RECORDED:
            unsaved.append(path)
            return
        changes.append((
            path, kept, content, old.mode if old else "0644", new.mode if new else "0644",
        ))

    changed = after.changed_since(before)
    spelled = _earlier_spellings(before, after, changed)
    for path in changed:
        if path in spelled.values():
            continue
        # A file missing in the later scan may be there: the scan was cut off,
        # or Git stopped tracking it in a folder that is left out.
        old, new = before.files.get(path), after.files.get(path) or workspace_scan.seen_now(path)
        if old is not None and new is not None:
            if old.signature == new.signature:
                continue
            if old.content is None and old.signature[:2] == new.signature[:2]:
                continue  # Only metadata changed.
        elif old is None and before.held_other(path):
            unsaved.append(path)  # A link, say: its undo is not to delete the file.
            continue
        elif old is None and not before.covered(path):
            continue  # It may have been there before the command.
        if old is None and new is not None:
            created.append((path, new))
            continue
        if old is not None and old.content is None:
            unread[path] = old, new
            continue
        compare(path, old, new, old.content if old else None)
    # Kept contents come first, so that a command that changes more files
    # than are recorded is recorded as it was without Git.
    small = [path for path, (old, _new) in unread.items() if old.size <= workspace_scan.MAX_FILE_BYTES]
    asked = {path: unread[path][0] for path in small[:_BASH_MAX_RECORDED - len(changes)]}
    found = from_git(asked) if asked else {}
    for path, (old, new) in unread.items():
        if path in found:
            compare(path, old, new, found[path])
        else:
            unsaved.append(path)
    for path, new in created:
        old = before.files.get(spelled.get(path, ""))
        if old is None or old.content is not None:
            compare(path, old, new, old.content if old else None)
        elif old.signature[:2] != new.signature[:2]:
            unsaved.append(path)
    return changes, unsaved


def _earlier_spellings(before: workspace_scan.Scan, after: workspace_scan.Scan, changed: list[str]) -> dict[str, str]:
    """The earlier path of each new path that names the same file, when the earlier one still opens it.

    A name changed only in case is one, on macOS and Windows; so is a folder
    that was renamed and left a link under its old name. Nothing is gone and
    nothing is new, so a rewind must not delete the file under its new path.
    """
    new = {
        (after.files[path].device, after.files[path].signature[3]): path
        for path in changed if path in after.files and path not in before.files
    }
    found: dict[str, str] = {}
    for path in changed if new else ():
        if path in after.files:
            continue
        now = workspace_scan.seen_now(path)
        name = new.get((now.device, now.signature[3])) if now else None
        # Through a linked folder the old path may open a file that was never there.
        # A name changed in case stays the file's own, also when a program saved it anew.
        if name and (before.files[path].signature[3] == now.signature[3]
                     or path.casefold() == name.casefold() or names_one_file(path, name)):
            found[name] = path
    return found


def _replaced(before: workspace_scan.Scan, after: workspace_scan.Scan) -> list[str]:
    """The paths at which another file is now."""
    now = after.files.get
    return [path for path, item in before.files.items()
            if (new := now(path)) is not None and new is not item and new.signature[3] != item.signature[3]]


def _moved_files(
    before: workspace_scan.Scan, after: workspace_scan.Scan, changes: list[tuple[str, bytes | None, bytes | None, str, str]],
) -> dict[str, str]:
    """The earlier path of each file that a command moved, by the file itself or else by its content.

    The file may be new under its path or have taken the place of another one.
    When the earlier content was not kept, a file with the same inode or of the
    same size may be the earlier one, and is taken for it.
    """
    written = {path: new for path, _old, new, *_modes in changes if new is not None}
    if not written:
        return {}
    contents = {path: old for path, old, *_rest in changes}
    gone = [path for path in before.files if path not in after.files and workspace_scan.seen_now(path) is None]
    replaced = _replaced(before, after)
    unknown = {path: before.files[path] for path in (*gone, *replaced)
               if contents.get(path) is None and before.files[path].content is None}

    def same_file(item: SeenFile | None) -> tuple | None:
        # An inode alone may have been given to a new file after the old one was deleted.
        return item and (item.device, item.signature[3], *item.signature[:2])

    return pair_moves(
        {path: len(new) or None for path, new in written.items()}, {path: item.size or None for path, item in unknown.items()},
    ) | pair_moves(
        {path: (item.device, item.signature[3]) for path in written if (item := after.files.get(path))},
        {path: (item.device, item.signature[3]) for path, item in unknown.items()},
    ) | pair_moves(
        {path: new or None for path, new in written.items()}, {path: contents.get(path) or None for path in gone},
    ) | pair_moves(
        {path: same_file(after.files.get(path)) for path in written},
        {path: same_file(before.files[path]) for path in (*gone, *replaced)},
    )


def _moved_in(
    before: workspace_scan.Scan, after: workspace_scan.Scan, moved: dict[str, str],
    changes: list[tuple[str, bytes | None, bytes | None, str, str]], started_ns: int | None,
) -> set[str]:
    """The files that are older than the command and were not where the first scan looked.

    A rewind cannot know where such a file came from, and it may be the only copy.
    A copy that kept the times of its original in this folder is not one.
    """
    found: dict[str, bytes] = {}
    for path, _old, new, *_modes in changes if started_ns else ():
        item, earlier = after.files.get(path), before.files.get(path)
        if (new and item is not None and path not in moved
                and (earlier is None or earlier.signature[3] != item.signature[3])
                and workspace_scan.older_than(
                    path, item, started_ns, took_a_place=earlier is not None,
                    names_made=before.names_made(path),
                )):
            found[path] = new
    if not found:
        return set()
    identity = lambda item: (item.device, item.signature[3])
    seen_before = {identity(item): item.signature[:2] for item in before.files.values()}
    sizes = {len(new) for new in found.values()}
    originals: dict[int, list[tuple[str, SeenFile]]] = {}
    for path, item in after.files.items():
        if item.size in sizes and seen_before.get(identity(item)) == item.signature[:2]:
            originals.setdefault(item.size, []).append((path, item))

    def is_copy(content: bytes) -> bool:
        return any((item.content or workspace_scan.read_seen(path, item)) == content
                   for path, item in originals.get(len(content), [])[:_BASH_MAX_RECORDED])

    # A file that was written to and then moved keeps neither its time nor its content, but its inode.
    return {path for path, new in found.items() if identity(after.files[path]) not in seen_before and not is_copy(new)}


def _lost(
    before: workspace_scan.Scan, unsaved: list[str], from_git: Callable[[dict[str, SeenFile]], dict[str, bytes]],
) -> list[dict]:
    """What is known of the contents that changed files had and that were not recorded."""
    had = {path: item for path in unsaved if (item := before.files.get(path)) is not None and item.size}
    digests = {path: item.digest or workspace_scan.digest_of(item.content)
               for path, item in had.items() if item.digest or item.content}
    asked: dict[str, SeenFile] = {}
    left = workspace_scan.MAX_DIGEST_BYTES
    for path, item in had.items() if before.index is not None else ():
        if path not in digests and item.size <= left and len(asked) < _BASH_MAX_RECORDED:
            asked[path] = item
            left -= item.size
    if asked:
        digests |= {path: workspace_scan.digest_of(content) for path, content in from_git(asked).items()}
    return [{"path": path, "size": item.size, **({"digest": digests[path]} if path in digests else {})}
            for path, item in had.items()]


def _folder_modes(path: str, root: str, before: workspace_scan.Scan) -> dict[str, str]:
    """The access rights the folders of a deleted file had before the command."""
    return folder_modes(path, root, lambda folder: (
        listing.mode_bits if (listing := before.listings.get(folder)) is not None else None))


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
        workspace = workspace_scan.workspace(workdir)
        after = workspace.scan(pre_state["max_files"])
        before: workspace_scan.Scan = _paired_by_file(pre_state["scan"], after)
        truncated = before.truncated or after.truncated
        from_git = lambda files: workspace_scan.contents_from_git(workspace.root, before.index, files)
        changes, unsaved = _bash_differences(before, after, learn=workspace.learn, from_git=from_git)
        moved = _moved_files(before, after, changes)
        # Without the earlier path a rewind could only delete the file at its new one.
        saved = {change[0] for change in changes}
        alone = {path for path, old, *_rest in changes if old is None and moved.get(path, path) not in saved}
        unsaved += sorted(alone)
        changes = [change for change in changes if change[0] not in alone]
        moved_in = _moved_in(before, after, moved, changes, pre_state.get("started_ns"))
        lost = _lost(before, unsaved, from_git) if unsaved else []
        workspace_scan.bound_kept()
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
                unsaved = [path for path in unsaved if not elsewhere(path)]
                # An edit tool of this turn that wrote a file meanwhile saved what it had.
                named = set(unsaved) - {row["path"] for row in store.list_file_history(turn_id)
                                        if int(row.get("first_sequence") or 0) > since} if lost else ()
                lost = [row for row in lost if row["path"] in named]
                if lost:
                    sequence = store._next_mutation_sequence()
                    lost = [{**row, "sequence": sequence} for row in lost]
                checkpoints.note_shell_gaps(
                    turn_id, reasons, unsaved, lost, _written_contents(store.session_dir, turn_id) if lost else {})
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
                        workspace_root=workspace.root,
                        moved_from=moved.get(path),
                        moved_in=path in moved_in,
                        folder_modes=_folder_modes(path, workspace.root, before) if new is None else None,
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
