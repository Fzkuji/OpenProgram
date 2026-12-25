"""Turn-context helpers used by trusted file-mutating tools."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path, resolved_path, under

from . import manifest, workspace_scan
from .paths import is_elsewhere, listed_key, names_one_file, recorded_path, turn_manifest_path
from .prompt_checkpoints import PromptCheckpoints, current_mutation_sequence, writers_after, written_since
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


def checkpoint_before_edit(abs_path: str, content_src: str | None = None) -> tuple[dict | None, dict] | None:
    """Persist a prepared receipt before a trusted mutator writes; what :func:`checkpoint_abort_edit` takes back."""
    if not abs_path or not os.path.isabs(abs_path):
        return None
    abs_path = recorded_path(abs_path)
    _snapshot_turn(abs_path)
    with _locked_checkpoint() as active:
        if active is None:
            return None
        store, turn_id, shim = active
        _track_for_prompt(store, abs_path, content_src, turn_id, _prompt_lineage(shim))
        prepared = store.backup_before_edit(
            turn_id, abs_path, content_src=content_src,
            project_locator=_project_locator(shim, abs_path),
        )
        _register(shim, turn_id, propagate=True)
        return prepared


def checkpoint_after_edit(abs_path: str, operation: str | None = None, *, after: bytes | None) -> bool:
    """Commit a prepared receipt after ``after`` was written, or the file deleted (``None``)."""
    if not abs_path or not os.path.isabs(abs_path):
        return False
    abs_path = recorded_path(abs_path)
    with _locked_checkpoint() as active:
        if active is None:
            return False
        store, turn_id, shim = active
        store.commit_after_edit(turn_id, abs_path, after=after, operation=operation)
        _register(shim, turn_id, propagate=True)
        return True


def checkpoint_abort_edit(
    abs_path: str, error: str | None = None, *, unwritten: tuple[dict | None, dict] | None = None,
) -> None:
    """End an attempt that failed; with ``unwritten``, what preparing it returned, nothing of it stays on record."""
    if not abs_path:
        return
    abs_path = recorded_path(abs_path)
    with _locked_checkpoint() as active:
        if active is None:
            return
        store, turn_id, shim = active
        store.abort_edit(turn_id, abs_path, error, unwritten=unwritten)
        _register(shim, turn_id, propagate=False)


_BASH_MAX_RECORDED = 64
#: How long the end of a turn waits for the first copy of its project.
_FIRST_COPY_SECONDS = 2.0


def _scan_bash_workdir(
    workdir: str | Path, *, max_files: int = workspace_scan.MAX_FILES,
) -> tuple[dict[str, SeenFile], bool]:
    scan = workspace_scan.workspace(workdir).scan(max_files)
    return scan.files, scan.truncated


def _active_turn():
    """``(session store shim, turn id)`` of the turn that runs here, or ``None``."""
    from openprogram.state.store import _current_turn_id, _store

    owner = _checkpoint_owner.get()
    shim, turn_id = owner if owner is not None else (_store.get(), _current_turn_id.get())
    return (shim, turn_id) if shim is not None and turn_id else None


def _snapshot_folder(shim, workdir: str | Path, worktree: str | None) -> str | None:
    """The folder whose snapshots cover a command in ``workdir``: ``worktree``, or the conversation's project."""
    from openprogram.state.store.project import project_for_session
    from openprogram.state.store.project.location import bound_execution_state
    from openprogram.state.store.project.project_store import folder_is_here

    if worktree and _lies_in(workdir, worktree):
        return worktree
    project = project_for_session(shim.session_id)
    if project is None or not getattr(project, "path", "") or getattr(project, "is_default", False):
        return None
    if not folder_is_here(project) or bound_execution_state(project) is not None:
        return None
    return os.path.expanduser(str(project.path))


def _why_no_folder(shim) -> str | None:
    """The reason of ``NoSnapshot`` for a conversation :func:`_snapshot_folder` finds no folder for.

    ``None`` for a project on another machine, whose files no scan here looks for either.
    """
    from openprogram.state.store.project import project_for_session
    from openprogram.state.store.project.project_store import folder_is_here

    project = project_for_session(shim.session_id)
    if project is None or not getattr(project, "path", "") or getattr(project, "is_default", False):
        return "home"
    return "no_folder" if folder_is_here(project) else None


#: The reasons noted for running turns, so that each is written once.
_noted: set[tuple[str, str, str]] = set()


def _note_no_snapshot(shim, turn_id: str, reason: str | None) -> None:
    """Keep why a tool of the turn had no snapshot, for Rewind and Review to say."""
    if reason is None:
        return
    key = str(shim.store._session_dir(shim.session_id)), turn_id, reason
    if key in _noted:
        return
    try:
        with _locked_checkpoint() as active:
            if active is not None:
                PromptCheckpoints(active[0].session_dir).note_no_snapshot(turn_id, reason)
        if len(_noted) > 10_000:
            _noted.clear()
        _noted.add(key)
    except Exception:
        _log.debug("the reason for no snapshot is not noted", exc_info=True)


def _lies_in(path: str | Path, folder: str | Path) -> bool:
    return under(os.path.normcase(resolved_path(path)), os.path.normcase(resolved_path(folder)))


#: The snapshot from before the first edit or command of each running turn.
_turns: dict[tuple[str, str], Any] = {}
#: How many loops of each turn run: a function called in a turn has one of its own.
_loops: Counter[tuple[str, str]] = Counter()
#: The turns that ended last. A snapshot that was still being taken then is not kept for them.
_ended_turns: OrderedDict[tuple[str, str], None] = OrderedDict()
_ENDED_TURNS = 10_000
_turns_lock = threading.Lock()


def _turn_key(shim, turn_id: str) -> tuple[str, str]:
    return str(shim.store._session_dir(shim.session_id)), turn_id


def begin_turn() -> None:
    """The turn that runs here starts, or goes on; :func:`finish_turn` is the other end."""
    active = _active_turn()
    if active is not None:
        key = _turn_key(*active)
        with _turns_lock:
            _loops[key] += 1
            _ended_turns.pop(key, None)


def _keep_for_turn(key: tuple[str, str], point) -> None:
    """Hold the snapshot for :func:`finish_turn`, unless that ran while the snapshot was taken."""
    from openprogram.state.store.snapshot import project_snapshots

    with _turns_lock:
        if key not in _ended_turns and _turns.get(key) is None:
            _turns[key] = point
            return
    if point is not None:
        project_snapshots.drop(point)


def _snapshot_turn(path: str) -> None:
    """Take the snapshot :func:`finish_turn` compares with, before the first edit of a turn in its project.

    An edit does not wait for the first copy of a project: without one, the
    turn has only the records of its tools.
    """
    from openprogram.state.store.snapshot import project_snapshots
    from openprogram.state.facts.execution import current_worktree

    active = _active_turn()
    if active is None or _turn_key(*active) in _turns or project_snapshots.mode() == project_snapshots.SCAN:
        return
    shim, turn_id = active
    try:
        folder = _snapshot_folder(shim, path, current_worktree())
        if folder is None or not _lies_in(path, folder):
            return
        point = project_snapshots.take(folder, shim.session_id, turn_id, wait=0, tool="turn")
        _keep_for_turn(_turn_key(shim, turn_id), point)
    except project_snapshots.NoSnapshot as reason:
        if reason.reason != "first_copy":
            _keep_for_turn(_turn_key(shim, turn_id), None)
    except Exception:
        _keep_for_turn(_turn_key(shim, turn_id), None)
        _log.warning("no snapshot before the first edit of a turn", exc_info=True)


def finish_turn() -> None:
    """Record what else changed in the project until the turn that runs here ends.

    That is what no tool recorded: the work of commands left running and of
    tools that say nothing about files.
    """
    active = _active_turn()
    if active is None:
        return
    shim, turn_id = active
    key = _turn_key(shim, turn_id)
    with _turns_lock:
        point = _turns.pop(key, None)
        _loops[key] -= 1
        if _loops[key] <= 0:
            del _loops[key]
            _ended_turns[key] = None
            while len(_ended_turns) > _ENDED_TURNS:
                _ended_turns.popitem(last=False)
    record_left_running()
    if point is not None:
        try:
            _record_snapshot({"snapshot": point, "sequence": point.sequence}, still_running=False, tool="turn", rest=True)
        except Exception:
            _log.warning("the changes until the end of a turn are not recorded", exc_info=True)


def record_left_running(session_id: str | None = None, *, last: bool = False) -> list[str]:
    """Record what changed since something was left running in a conversation, and return the turns it is recorded in.

    That is the turn that runs here, when no ``session_id`` is given, and else
    the last one that ended while it ran. A command that still runs is asked about again
    the next time; an outside agent too, until ``last``: its next turn starts.
    What was running when the process of the Worker ended is recorded once.
    """
    from openprogram.state.store import default_store
    from openprogram.state.store.snapshot import project_snapshots

    active = _active_turn() if session_id is None else None
    if session_id is None:
        if active is None:
            return []
        session_id = active[0].session_id
    turns = []
    try:
        points = project_snapshots.left_running(session_id)
        store = default_store() if points else None
    except Exception:
        _log.warning("what was left running in %s is not recorded", session_id, exc_info=True)
        return []
    for point in points:
        shim, turn_id = active or (SimpleNamespace(store=store, session_id=session_id), point.turn_id)
        token = _checkpoint_owner.set((shim, turn_id))
        try:
            goes_on = _command_runs(point.command) if point.command else point.left and not last
            recorded, _root = _record_snapshot(
                {"snapshot": point._replace(turn_id=turn_id), "sequence": point.sequence},
                still_running=goes_on, tool=point.tool, rest=True)
            if recorded and turn_id not in turns:
                turns.append(turn_id)
        except Exception:
            _log.warning("what was left running in %s is not recorded", session_id, exc_info=True)
        finally:
            _checkpoint_owner.reset(token)
    return turns


def _command_runs(command: str) -> bool:
    from openprogram.state.facts import host

    return host.command_runs(command)


class _FirstCopy:
    """The first copy of a project, taken up when it is complete for something that started before."""

    def __init__(self, folder: str, shim, turn_id: str, sequence: int, tool: str) -> None:
        self._take = {"session_id": shim.session_id, "turn_id": turn_id, "sequence": sequence, "tool": tool}
        self.root = folder
        self._lock = threading.Lock()
        self._point = None
        #: Why there is none (``NoSnapshot.reason``).
        self.reason = "first_copy"
        self._over = False
        self._waits = True
        self._waiting = threading.Thread(target=self._wait, name="first-snapshot-of-a-turn", daemon=True)

    def before(self, until: float):
        """The snapshot, if the copy is complete before ``until`` (:func:`time.monotonic`); else it is taken up later."""
        from openprogram.state.store.snapshot import project_snapshots

        try:
            store = project_snapshots.open_store(self.root)
            store.begin_first_copy(until - time.monotonic())
        except project_snapshots.NoSnapshot as refusal:
            self.reason = refusal.reason
            return None
        self._waits, store.waited = not store.waited, True
        self._take["before"] = time.monotonic()
        self._waiting.start()
        self._waiting.join(max(0.0, until - time.monotonic()) if self._waits else 0)
        with self._lock:
            return self._point

    def _wait(self) -> None:
        from openprogram.state.store.snapshot import project_snapshots

        try:
            point = project_snapshots.take_first(self.root, **self._take)
        except project_snapshots.NoSnapshot as reason:
            _log.info("the scan covers this turn, there is no snapshot: %s", reason)
            self.reason = reason.reason
            return
        except Exception:
            _log.warning("the scan covers this turn, the snapshot failed", exc_info=True)
            return
        with self._lock:
            if not self._over:
                self._point = point
                return
        project_snapshots.drop(point)

    def close(self, seconds: float):
        """The snapshot, if there is one within ``seconds``."""
        if self._waiting.ident is not None:
            self._waiting.join(seconds if self._waits else 0)
        with self._lock:
            self._over = True
            return self._point


def _snapshot_before(
    shim, turn_id: str, workdir: str | Path, worktree: str | None, tool: str, wait: float | None, sequence: int,
):
    """``(snapshot, whether it covers workdir)``; no snapshot where there can be none.

    A first copy of the folder that is not complete is a :class:`_FirstCopy`.
    """
    from openprogram.state.store.snapshot import project_snapshots

    if project_snapshots.mode() == project_snapshots.SCAN:
        _note_no_snapshot(shim, turn_id, "off")
        return None, False
    folder = _snapshot_folder(shim, workdir, worktree)
    if folder is None:
        _note_no_snapshot(shim, turn_id, _why_no_folder(shim))
        return None, False
    try:
        if _lies_in(workdir, folder) and not project_snapshots.open_store(folder).complete():
            # The scan lists the folder first; both at once take longer.
            return _FirstCopy(folder, shim, turn_id, sequence, tool), False
        point = project_snapshots.take(folder, shim.session_id, turn_id, wait=wait, tool=tool)
        if wait is None:
            _share_with_turn(shim, turn_id, point)
        return point, _lies_in(workdir, folder)
    except project_snapshots.NoSnapshot as reason:
        _log.info("the scan covers this command, there is no snapshot: %s", reason)
        _note_no_snapshot(shim, turn_id, reason.reason)
    except Exception:
        _log.warning("the scan covers this command, the snapshot failed", exc_info=True)
        _note_no_snapshot(shim, turn_id, "failed")
    return None, False


def _share_with_turn(shim, turn_id: str, point) -> None:
    """Let :func:`finish_turn` compare with the snapshot before the first command of a turn."""
    from openprogram.state.store.snapshot import project_snapshots

    key = _turn_key(shim, turn_id)
    if _turns.get(key) is None and key not in _ended_turns:
        _keep_for_turn(key, project_snapshots.share(point, "turn"))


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
    worktree: str | None = None,
    max_files: int = workspace_scan.MAX_FILES,
    max_total_bytes: int = workspace_scan.MAX_CONTENT_BYTES,
    tool: str = "bash",
    wait: float | None = None,
) -> dict[str, Any] | None:
    """What the files are before a command, when an active session turn can record rewind history.

    A snapshot of the project where there can be one. The scan of ``workdir``,
    with its limits, where there is none and for a folder outside the project.
    ``worktree`` is the one the conversation works in, if any. ``tool`` names
    what runs. ``wait`` is for a whole turn of an outside agent: how many
    seconds the first turn in a project waits; a command waits ``FIRST_SECONDS``.
    When the first copy takes longer, the scan covers what changes until it is
    complete; that of a turn with the contents it could read in that time.
    """
    if not workdir or os.environ.get("OPENPROGRAM_BASH_CHECKPOINT", "1").strip() == "0":
        return None
    from openprogram.state.store.snapshot import project_snapshots

    try:
        active = _active_turn()
        if active is None:
            return None
        # Read first: a write by another conversation from here on is later.
        sequence, started_ns = current_mutation_sequence(), time.time_ns()
        until = time.monotonic() + (project_snapshots.FIRST_SECONDS if wait is None else wait)
        point, covers = _snapshot_before(*active, workdir, worktree, tool, wait, sequence)
        if covers:
            if project_snapshots.mode() != project_snapshots.COMPARE:
                return {"snapshot": point, "sequence": sequence}
        workspace = workspace_scan.workspace(workdir)
        scan = workspace.scan(max_files)
        copied, first = None, isinstance(point, _FirstCopy)
        # On Windows a virus scanner looks at each file as it is first opened. The copy of a checkout starts from
        # what Git has stored and opens few, so a command waits for it before it reads contents, which a complete
        # copy makes unnecessary.
        copy_first = first and wait is None and os.name == "nt"
        if copy_first:
            copied = point.before(until)
        covered = copied is not None and not copied.unsure and project_snapshots.mode() != project_snapshots.COMPARE
        if not covered:
            # With no copy to wait for, half the time: the next turn reads on from there.
            workspace.keep_contents(
                scan, max_total_bytes, None if wait is None else until if first else until - wait / 2)
        if first and not copy_first:
            copied = point.before(until)
            covered = copied is not None and not copied.unsure and project_snapshots.mode() != project_snapshots.COMPARE
        if not covered and any(item.content is None for item in scan.files.values()):
            shim, turn_id = active
            written = _written_contents(shim.store._session_dir(shim.session_id), turn_id)
            workspace.name_contents(scan, set(written.values()), workspace_scan.MAX_DIGEST_BYTES)
        state = {"snapshot": copied or point, "scan": scan, "sequence": sequence, "started_ns": started_ns,
                 "max_files": max_files}
        if copied is not None:
            state["unsure"] = copied.unsure or None
            if wait is None and not copied.unsure:
                _share_with_turn(*active, copied)
            if covered:
                del state["scan"]
        return state
    except Exception:
        _log.debug("prepare_bash_checkpoint skipped", exc_info=True)
        return None


async def prepared_in_thread(prepare: Callable[..., dict[str, Any] | None], *args: Any, **options: Any) -> dict[str, Any] | None:
    """What ``prepare`` answers, one of the two functions here that look at the files before a tool.

    It runs in a thread. When the turn is stopped while it runs, nobody records
    what comes after, so what it answers is dropped.
    """
    lock, answers, over = threading.Lock(), [], False

    def work() -> None:
        state = prepare(*args, **options)
        with lock:
            if not over:
                answers.append(state)
                return
        _discard(state)

    try:
        await asyncio.to_thread(work)
    except asyncio.CancelledError:
        with lock:
            over = True
        for state in answers:
            _discard(state)
        raise
    return answers[0]


def _discard(state: dict[str, Any] | None) -> None:
    """Forget the snapshot of a tool that did not run."""
    from openprogram.state.store.snapshot import project_snapshots

    point = (state or {}).get("snapshot")
    if isinstance(point, _FirstCopy):
        point = point.close(0)
    if point is not None:
        project_snapshots.drop(point)


def prepare_unreported_changes(tool: str) -> dict[str, Any] | None:
    """What the files are before ``tool`` runs, which changes files and does not say which: an MCP server's, say.

    The snapshot is the turn's: :func:`finish_turn` compares with it, so
    later tools of the turn take none, and the answer is ``None``. Any other
    answer is for :func:`record_unreported_changes` once the tool returned:
    the scan covers the tool, the first copy of the project goes on, or the
    snapshot of the turn is of another folder.
    """
    from openprogram.state.facts.execution import current_worktree
    from openprogram.state.store.snapshot import project_snapshots

    active = _active_turn()
    if active is None:
        return None
    try:
        worktree = current_worktree()
        folder = worktree or _snapshot_folder(active[0], "", None)
        if folder is None:
            _note_no_snapshot(*active, _why_no_folder(active[0]))
            return None
        if not os.path.isdir(folder):
            return None  # The project is on another machine.
        point = _turns.get(_turn_key(*active))
        if point is not None and _lies_in(folder, point.root):
            return None
    except Exception:
        _log.debug("prepare_unreported_changes skipped", exc_info=True)
        return None
    state = prepare_bash_checkpoint(folder, worktree=worktree, tool=tool)
    if state is None:
        return None
    point = _turns.get(_turn_key(*active))
    # The turn holds one snapshot; after a change of the worktree it is of another folder.
    if "scan" not in state and point is not None and point.root == state["snapshot"].root:
        project_snapshots.drop(state["snapshot"])
        return None
    return {**state, "folder": folder}


def record_unreported_changes(tool: str, state: dict[str, Any] | None, *, left: str | None = None) -> None:
    """Record what changed while ``tool`` ran, where :func:`finish_turn` does not.

    ``left`` is the background session in which the tool goes on:
    :func:`record_left_running` records what it changes later.
    """
    from openprogram.state.facts.execution import current_worktree

    folder = state.pop("folder") if state is not None else None
    if left is not None and state is None and (folder := current_worktree()) and os.path.isdir(folder):
        state = prepare_bash_checkpoint(folder, worktree=folder, tool=tool)
    record_bash_mutations(folder, state, still_running=left is not None, tool=tool, command=left)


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
    elsewhere: Callable[[str], bool] | None = None,
) -> tuple[list[tuple[str, bytes | None, bytes | None, str, str]], list[str]]:
    """``(changes, paths whose content before or after was not kept)``.

    ``from_git`` finds the earlier contents of files whose content was not
    kept; ``learn`` is told what was read of a changed file; a path that is
    recorded ``elsewhere`` is left out. New files come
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

    changed = [path for path in after.changed_since(before) if elsewhere is None or not elsewhere(path)]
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


def note_unrecorded_changes(reason: str) -> None:
    """Say that the running turn may have changed files no scan looks for: ``other_machine`` or
    ``third_party_agent`` (``PromptCheckpoints.note_shell_gaps``)."""
    try:
        with _locked_checkpoint() as active:
            if active is not None:
                store, turn_id, _shim = active
                PromptCheckpoints(store.session_dir).note_shell_gaps(turn_id, {reason}, [])
    except Exception:
        _log.debug("unrecorded changes not noted", exc_info=True)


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
    workdir: str | Path | None, pre_state: dict[str, Any] | None, *, still_running: bool = False, tool: str = "bash",
    command: str | None = None,
) -> list[str]:
    """Record the files that changed while a shell command ran, as ``observed``.

    A snapshot or a scan shows that a file changed, not who changed it: the
    user, another program or the command. A rewind lists these paths and puts
    them back only when asked. ``still_running`` says it goes on, and
    ``command`` is its command session: with a snapshot,
    :func:`record_left_running` records its later changes. A scan does not look
    for them. ``tool`` names what ran.
    """
    if not pre_state or not workdir:
        return []
    recorded: list[str] = []
    covered = None
    if isinstance(pre_state.get("snapshot"), _FirstCopy):
        # The turn is over, so this is not the wait of its start; it is due once in a project.
        first = pre_state["snapshot"]
        pre_state["snapshot"] = first.close(_FIRST_COPY_SECONDS)
        if pre_state["snapshot"] is None and (active := _active_turn()) is not None:
            _note_no_snapshot(*active, first.reason)
        pre_state["unsure"] = pre_state["snapshot"].unsure if pre_state["snapshot"] is not None else None
    if pre_state.get("snapshot") is not None:
        if command is not None:
            pre_state["snapshot"] = pre_state["snapshot"]._replace(command=command)
        try:
            recorded, covered = _record_snapshot(pre_state, still_running=still_running, tool=tool)
        except Exception:
            _log.warning("the changes of a command are not recorded", exc_info=True)
    if "scan" not in pre_state:
        return recorded
    try:
        recorded += _record_scan(workdir, pre_state, still_running=still_running, covered=covered)
    except Exception:
        _log.debug("record_bash_mutations failed", exc_info=True)
    return recorded


def _writers_elsewhere(store: CheckpointStore, turn_id: str, since: int, paths: list[str]) -> set[str]:
    """Those of ``paths`` an edit tool of another conversation or turn wrote after ``since``."""
    session = store.session_dir.name
    found: set[str] = set()
    own: set[str] = set()
    for path, writers in written_since(paths, since).items():
        (found if writers - {session} else own).add(path)
    if own:
        for prompt in PromptCheckpoints(store.session_dir).all():
            for turn in prompt.get("turn_ids") or []:
                for row in store.list_file_history(turn) if turn != turn_id else ():
                    if row.get("recoverability") != "observed" and int(row.get("mutation_sequence") or 0) > since:
                        found |= {path for path in own if names_one_file(str(row.get("path") or ""), path)}
    return found


def _note_gaps(store: CheckpointStore, turn_id: str, reasons: set[str], unsaved: list[str], lost: list[dict], since: int) -> None:
    """Note what is not recorded, and of the contents in ``lost`` those that no edit tool of this turn saved meanwhile."""
    if not reasons and not unsaved:
        return
    named = set(unsaved) - {row["path"] for row in store.list_file_history(turn_id)
                            if int(row.get("first_sequence") or 0) > since} if lost else ()
    lost = [row for row in lost if row["path"] in named]
    if lost:
        sequence = store._next_mutation_sequence()
        lost = [{**row, "sequence": sequence} for row in lost]
    PromptCheckpoints(store.session_dir).note_shell_gaps(
        turn_id, reasons, unsaved, lost, _written_contents(store.session_dir, turn_id) if lost else {})


def _lost_large(snapshot, unsaved: list[str]) -> list[dict]:
    """What is known of the large files that changed and that the snapshot before left out: their sizes."""
    left_out = lambda path: snapshot.notes.left_out.get(os.path.relpath(path, snapshot.root).replace(os.sep, "/"))
    return [{"path": path, "size": reason[1]} for path in unsaved
            if isinstance(reason := left_out(path), list) and reason[0] == "large"]


def _modes_in(snapshot) -> Callable[[str], int | None]:
    """A function that returns the access rights a folder of the project had in a snapshot."""
    mode_of = snapshot.notes.mode_of_folder()

    def of(folder: str) -> int | None:
        name = os.path.relpath(folder, snapshot.root).replace(os.sep, "/")
        return mode_of("" if name == "." else name)
    return of


def _record_snapshot(
    pre_state: dict[str, Any], *, still_running: bool, tool: str, rest: bool = False,
) -> tuple[list[str], str | None]:
    """``(recorded paths, the folder a snapshot after the command covers)``.

    With ``rest``, a file the turn has a record of that ends as the file is
    now stays as it is recorded.
    """
    from openprogram.state.store.snapshot import project_snapshots

    point = pre_state["snapshot"]
    reasons = set()
    changes = project_snapshots.Changes([], [], [])
    root = point.snapshot.root
    try:
        changes = project_snapshots.record(point, tool=tool, still_running=still_running)
    except project_snapshots.NoSnapshot as reason:
        _log.warning("no snapshot after a command in %s: %s", root, reason)
        reasons.add("snapshot_failed")
        root = None
    pre_state["changes"] = changes
    if not changes.files and not changes.unsaved and not reasons:
        return [], root
    with _locked_checkpoint() as active:
        if active is None:
            return [], root
        store, turn_id, shim = active
        since = int(pre_state["sequence"])
        elsewhere = _writers_elsewhere(
            store, turn_id, since, [*(change.path for change in changes.files), *changes.unsaved])
        unsaved = [path for path in changes.unsaved if path not in elsewhere]
        _note_gaps(store, turn_id, reasons, unsaved, _lost_large(point.snapshot, unsaved), since)
        files = [change for change in changes.files if change.path not in elsewhere]
        if rest and files:
            state = lambda value: (value.get("kind"), value.get("digest"), value.get("mode"))
            known = {listed_key(str(row.get("path"))): state(row.get("after") or {})
                     for row in store.list_file_history(turn_id)}
            files = [change for change in files if known.get(listed_key(change.path)) != state(change.after)]
        recorded = store.record_observed_changes(
            turn_id, files, since=since, workspace_root=point.snapshot.root, beside=changes.beside,
            project_locator=_project_locator(shim, files[0].path) if files else None,
            empty_folders=changes.empty_folders, root_removed=not os.path.isdir(filesystem_path(point.snapshot.root)),
            moved_in=changes.moved_in, mode_of=_modes_in(point.snapshot),
        )
        if recorded:
            _register(shim, turn_id, propagate=False)
        return recorded, root


def _log_differences(snapshots, scanned: list[tuple[str, bytes | None, bytes | None, str, str]]) -> None:
    """Log each change the scan has and the snapshots do not, or have with another content."""
    digest = lambda content: None if content is None else f"sha256:{hashlib.sha256(content).hexdigest()}"
    known = {change.path: (change.before.get("digest"), change.after.get("digest")) for change in snapshots.files}
    for path, old, new, *_modes in scanned:
        if known.get(path) != (digest(old), digest(new)):
            _log.warning("snapshots and scan differ in %s: %s", path, "missed" if path not in known else "other content")


def _record_scan(
    workdir: str | Path, pre_state: dict[str, Any], *, still_running: bool, covered: str | None,
) -> list[str]:
    """Record what a scan found; below ``covered`` a snapshot already did, and differences to it are logged."""
    workspace = workspace_scan.workspace(workdir)
    after = workspace.scan(pre_state["max_files"])
    before: workspace_scan.Scan = _paired_by_file(pre_state["scan"], after)
    truncated = before.truncated or after.truncated
    # Of what changed until a first copy was complete, only the scan has the state before.
    unsure = pre_state.get("unsure")
    held = lambda path: covered is not None and under(path, covered) and path not in (unsure or ())
    from_git = lambda files: workspace_scan.contents_from_git(workspace.root, before.index, files)
    changes, unsaved = _bash_differences(
        before, after, learn=workspace.learn, elsewhere=None if unsure is None else held, from_git=from_git)
    moved = _moved_files(before, after, changes)
    # Without the earlier path a rewind could only delete the file at its new one.
    saved = {change[0] for change in changes}
    alone = {path for path, old, *_rest in changes if old is None and moved.get(path, path) not in saved}
    unsaved += sorted(alone)
    changes = [change for change in changes if change[0] not in alone]
    workspace_scan.bound_kept()
    reasons = {name for name, holds in (
        ("scan_limit", truncated), ("background", still_running),
    ) if holds}
    if covered is not None:
        if unsure is None:
            _log_differences(pre_state["changes"], [change for change in changes if held(change[0])])
            if under(workspace.root, covered):
                return []
        changes = [change for change in changes if not held(change[0])]
        unsaved = [path for path in unsaved if not held(path)]
        if unsure is not None:
            reasons.discard("background")
    moved_in = _moved_in(before, after, moved, changes, pre_state.get("started_ns"))
    lost = _lost(before, unsaved, from_git) if unsaved else []
    if not changes and not unsaved and not reasons:
        return []
    recorded: list[str] = []
    with _locked_checkpoint() as active:
        if active is None:
            return []
        store, turn_id, shim = active
        follows = _prompt_lineage(shim)
        checkpoints = PromptCheckpoints(store.session_dir)
        since = int(pre_state["sequence"])
        # The write belongs to the record that edit tool made.
        elsewhere = _writers_elsewhere(store, turn_id, since, [*(change[0] for change in changes), *unsaved])
        _note_gaps(store, turn_id, reasons, [path for path in unsaved if path not in elsewhere], lost, since)
        for path, old, new, old_mode, new_mode in changes:
            try:
                if path in elsewhere or store.explains_change(turn_id, path, old, new, since):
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
    return recorded


def checkpoint_before_mesh_edit(uri: str, before_bytes: bytes | None, mode: str = "") -> bool:
    """Track a file's state in PromptCheckpoints before a write to a paired computer or a project's machine.
    ``mode`` is the octal file mode of one about to be deleted."""
    if not is_elsewhere(uri):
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
                    **({"mode": mode} if mode else {}),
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
    mode: str = "",
) -> bool:
    """Commit such a write into CheckpointStore for unified rewind recovery. ``mode`` is the octal
    file mode, for a deleted file to come back with it."""
    if not is_elsewhere(uri):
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
                operation="modify",
                **({"before_mode": mode} if mode else {}),
            )
            _register(shim, turn_id, propagate=False)
            return True
    except Exception:
        _log.debug("checkpoint_after_mesh_edit skipped for %s", uri, exc_info=True)
        return False
