"""Chat attachments: one path policy, both directions.

Every file that travels through a chat message is named in one marker, written
and read by :mod:`openprogram.state.messages.attachment_markers`. An attachment
the conversation keeps lies in its ``files/``; who writes or reads the message
has its absolute path, and the record stores it without the folder.

The path policy lives here, because "which directories may a chat
attachment come from" is one question asked in two directions:

* :func:`readable_roots` — bytes the LOCAL web UI may fetch back for
  display (``/api/file-raw``). Everything already reachable through the
  files panel, plus the session workdirs, the other folders the
  conversation works in and the inbound channel attachment directories.
* :func:`sendable_roots` — files the AGENT may hand back to the user
  (the ``send_file`` tool). Deliberately narrower: the session's own
  workdir and the project it is bound to. Nothing else, because this
  direction lets a model name a path and have the system read it out.

A conversation with no project works in the default project's folder,
usually the home directory. Both sets add it as a :class:`WorkdirRoot`,
which refuses dot-folders, secret-looking files and the state directory
under it; ``sendable_roots`` adds it only while the conversation does not
deliver to a chat platform.

Both go through :func:`resolve_within`, which fully resolves symlinks
BEFORE testing containment — a symlink inside an allowed root pointing
at ``~/.ssh/id_rsa`` must not pass. Same guard the reference harnesses
use (hermes ``validate_media_delivery_path``, weclaw's allowed root).
"""
from __future__ import annotations

import functools
import logging
import os
import re
import stat
from pathlib import Path
from typing import Iterable, Optional

from openprogram.host._platform.filesystem import drive_path, renamed_by_windows
from openprogram.state.files.secret_names import is_secret_name

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Path policy
# ---------------------------------------------------------------------------

def _state_dir() -> Optional[Path]:
    try:
        from openprogram.state.paths import get_state_dir
        return Path(get_state_dir()).resolve()
    except Exception:  # noqa: BLE001
        return None


def project_root() -> Path:
    """The OpenProgram checkout the worker is serving, in lookup order:

      1. ``OPENPROGRAM_PROJECT_ROOT`` (deployment override).
      2. The directory containing ``openprogram/``.
      3. Process cwd.
    """
    env = os.environ.get("OPENPROGRAM_PROJECT_ROOT")
    if env:
        p = Path(os.path.expanduser(env)).resolve()
        if p.is_dir():
            return p
    try:
        import openprogram
        parent = Path(openprogram.__file__).resolve().parent.parent
        if parent.is_dir():
            return parent
    except Exception:  # noqa: BLE001
        return Path(os.getcwd()).resolve()
    return Path(os.getcwd()).resolve()


def _session_project(session_id: str):
    """The project the conversation's record names, or ``None``."""
    from openprogram.state.store.project import project_store as _projects
    return _projects.project_for_session(session_id)


def _bound_project_dir(session_id: str | None) -> list[Path]:
    """The directory of the REAL project this session is bound to.

    Two traps, both verified against a live state dir rather than
    reasoned about:

    * ``project_workdir_for`` falls back to the default project when a
      session is unbound, so it can never answer "is this bound".
    * Every session is auto-bound to the DEFAULT project, whose path is
      the user's home directory. Taking that binding at face value makes
      ``$HOME`` a plain root for every ad-hoc chat. The default project
      is not a project the user pointed the agent at; it is the absence
      of one, and its folder is a :class:`WorkdirRoot` instead
      (:func:`_conversation_workdir`).
    """
    if not session_id:
        return []
    try:
        proj = _session_project(session_id)
    except Exception:  # noqa: BLE001
        return []
    if proj is None or getattr(proj, "is_default", False):
        return []
    path = getattr(proj, "path", None)
    if not path:
        return []
    from openprogram.state.store.project.project_store import folder_is_here
    # A folder on another machine: one of the same path here is not the project's.
    if not folder_is_here(proj):
        return []
    p = Path(os.path.expanduser(str(path)))
    return [p.resolve()] if p.is_dir() else []


class WorkdirRoot(Path):
    """The folder a conversation with no project works in, as a root.

    That folder is the default project's, usually the home directory, so
    containment alone would admit ``~/.ssh``. :func:`resolve_within`
    asks :meth:`admits` as well: nothing under a dot-folder or a
    dot-file (``~/.ssh``, ``~/.aws``, ``~/.openprogram*``, ``.env``),
    nothing in the system's per-app data folder (``Library`` on macOS,
    ``AppData`` on Windows: keychains, browser profiles and cookies live
    there, and no deliverable does), no file whose name marks a secret,
    and nothing in the state directory, whose conversation folders are
    roots of their own.
    """

    _APP_DATA = frozenset({"library", "appdata"})

    def admits(self, target: Path) -> bool:
        try:
            parts = target.relative_to(self).parts
        except ValueError:
            return False
        if any(part.startswith(".") or part.lower() in self._APP_DATA
               for part in parts):
            return False
        # An .asc file can be a key of GnuPG, and elsewhere a text in AsciiDoc.
        if is_secret_name(target.name) or target.suffix.lower() == ".asc":
            return False
        state = _state_dir()
        if state is not None and (target == state or target.is_relative_to(state)):
            return False
        return True


def _conversation_workdir(session_id: str | None) -> list[Path]:
    """The folder a conversation with no project works in, guarded.

    Only for a conversation that exists and is not bound to a real
    project: a bound one already has its project as a root. Its folder is
    the default project's path, where the turn's tools run
    (``openprogram.runtime.conversation.session_settings.workdir.apply_default_workdir``),
    so a deck the agent built there can be opened and attached.
    """
    if not session_id or not _session_meta(session_id):
        return []
    try:
        proj = _session_project(session_id)
        if proj is not None and not getattr(proj, "is_default", False):
            return []
        if proj is None:
            from openprogram.state.store.project import project_store as _projects
            proj = _projects.get_default_project()
    except Exception:  # noqa: BLE001
        return []
    path = getattr(proj, "path", None)
    if not path:
        return []
    p = Path(os.path.expanduser(str(path))).resolve()
    # A default folder set to the filesystem root (or a service account
    # whose home is ``/``) would make the whole disk a root.
    if p == Path(p.anchor) or not p.is_dir():
        return []
    return [WorkdirRoot(p)]


def _working_folders(session_id: str | None) -> list[Path]:
    """The other folders a conversation works in, beside its project's.

    The user chose each, as they chose the project. One that holds the
    home folder is guarded as that folder is (:class:`WorkdirRoot`).
    """
    if not session_id:
        return []
    try:
        from openprogram.state.store.project.project_store import folder_is_here
        folders = _session_meta(session_id).get("additional_working_dirs")
        # They are on the machine of the project.
        if not folders or not folder_is_here(_session_project(session_id)):
            return []
        home = Path.home().resolve()
        paths = [Path(os.path.expanduser(str(folder))).resolve() for folder in folders]
    except Exception:  # noqa: BLE001
        return []
    return [WorkdirRoot(p) if home.is_relative_to(p) else p
            for p in paths if p != Path(p.anchor) and p.is_dir()]


def _delivers_to_channel(session_id: str) -> bool:
    """Whether this conversation's replies also go to a chat platform:
    an owner chat bound to one (``channel``), or one that arrived from a
    platform contact (``peer_id``). The second stays true after its
    binding is cleared, because the contact's next message is routed to
    the same conversation and its reply, files included, goes back to
    them. An unreadable record counts as delivering, so it gets the
    narrow set."""
    try:
        if not _session_repo_candidates(session_id):
            return True
        meta = _session_meta(session_id)
        return bool(meta.get("channel") or meta.get("peer_id"))
    except Exception:  # noqa: BLE001
        return True


def _channel_attachment_dirs() -> list[Path]:
    """``<state>/channels/*/accounts/*/attachments`` — where inbound
    Telegram/Discord/Slack files land. Globbed to the attachment leaf on
    purpose: ``credentials.json`` is that directory's sibling, so the
    account directory itself must never become a served root.
    """
    state = _state_dir()
    if state is None:
        return []
    try:
        return [p.resolve() for p in
                (state / "channels").glob("*/accounts/*/attachments")
                if p.is_dir()]
    except OSError:
        return []


def _is_link(info: os.stat_result) -> bool:
    """Whether an ``lstat`` names something that leads elsewhere: a symlink,
    or on Windows a junction."""
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0))


def _chats_roots(state: Path | None) -> list[Path]:
    """The folder of all conversations, where each keeps its files."""
    if state is None:
        return []
    from openprogram.state.store.session.files.placement import conversations_of
    folder = conversations_of(state / "projects")
    try:
        return [folder.resolve()] if folder.is_dir() else []
    except OSError:
        return []


def _session_meta(session_id: str) -> dict:
    """The fields of the conversation, read from its record alone."""
    from openprogram.state.store.record.database import StoreError
    from openprogram.state.store.record.record import record_at
    from openprogram.state.store.session.conversation import Conversation
    for folder in _session_repo_candidates(session_id):
        try:
            return Conversation(record_at(folder), session_id, read_only=True).read_meta()
        except (FileNotFoundError, StoreError):
            continue
    return {}


_SAFE_SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _antigravity_homes() -> list[Path]:
    try:
        from openprogram.state.store.session.external_import.antigravity import default_homes
        return [Path(home).resolve() for home in default_homes()]
    except Exception:  # noqa: BLE001
        return []


def _unsafe_import_cwd(target: Path, ag_homes: list[Path]) -> bool:
    """Whether ``imported_from.cwd`` itself sits inside a sensitive location.

    :class:`WorkdirRoot` only inspects segments *below* its root, so setting
    ``cwd`` directly to ``~/.ssh``, ``~/Library``, ``<state>``, or an
    Antigravity data/``brain`` directory would bypass those guards.
    """
    state = _state_dir()
    if state is not None and (target == state or target.is_relative_to(state)):
        return True
    try:
        home = Path.home().resolve()
        if target.is_relative_to(home):
            parts = target.relative_to(home).parts
            if any(part.startswith(".") or part.lower() in WorkdirRoot._APP_DATA
                   for part in parts):
                return True
    except (OSError, ValueError):
        return True
    for ag_home in ag_homes:
        brain_base = (ag_home / "brain").resolve()
        if (target == ag_home or target.is_relative_to(ag_home)
                or target == brain_base or target.is_relative_to(brain_base)):
            return True
    return False


def _external_import_roots(session_id: str | None) -> list[Path]:
    """Read-only display roots for a conversation imported from an external harness.

    Every root is wrapped in :class:`WorkdirRoot`, so dot-folders (including
    ``.system_generated``), secret-named files, ``Library``/``AppData``, and the
    OpenProgram state directory stay refused.
    """
    if not session_id:
        return []
    imported = _session_meta(session_id).get("imported_from")
    if not isinstance(imported, dict):
        return []
    roots: list[Path] = []
    ag_homes = _antigravity_homes()
    cwd = imported.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        try:
            from openprogram.state.store.project.project_store import folder_is_here
            proj = _session_project(session_id)
            if proj is None or folder_is_here(proj):
                p = Path(os.path.expanduser(cwd.strip())).resolve()
                if p != Path(p.anchor) and p.is_dir() and not _unsafe_import_cwd(p, ag_homes):
                    roots.append(WorkdirRoot(p))
        except Exception:  # noqa: BLE001
            _log.debug("ignoring unreadable imported_from.cwd for session %s", session_id, exc_info=True)
    if imported.get("agent") == "antigravity":
        source_id = imported.get("source_id")
        if isinstance(source_id, str) and _SAFE_SOURCE_ID.fullmatch(source_id):
            for ag_home in ag_homes:
                try:
                    brain_base = (ag_home / "brain").resolve()
                    entry = brain_base / source_id
                    if entry.is_symlink():
                        continue
                    candidate = entry.resolve()
                    if candidate != brain_base and candidate.is_relative_to(brain_base) and candidate.is_dir():
                        roots.append(WorkdirRoot(candidate))
                except (OSError, ValueError):
                    continue
    return roots


def readable_roots(session_id: str | None = None) -> list[Path]:
    """Directories whose bytes the local web UI may fetch for display."""
    roots = [project_root()]
    roots.extend(_chats_roots(_state_dir()))
    roots.extend(_channel_attachment_dirs())
    roots.extend(_bound_project_dir(session_id))
    roots.extend(_conversation_workdir(session_id))
    roots.extend(_working_folders(session_id))
    roots.extend(_external_import_roots(session_id))
    # A file an ``@name/...`` mention attached from a directory reference.
    from openprogram.state.directory_references import list_references
    roots.extend(Path(item.path) for item in list_references())
    # A file the user opened from the Explorer, outside every project.
    from openprogram.state import opened_files
    roots.extend(opened_files.readable())
    # The files of a knowledge collection, which a reply links to.
    from openprogram.state.knowledge.collections import viewer_paths
    roots.extend(viewer_paths())
    return roots


def _session_repo_candidates(session_id: str) -> list[Path]:
    """The folder of a conversation that exists, as a list of one.

    A look at its path alone: an attachment for a read-only HTTP request must
    not need a ``SessionStore``.
    """
    state = _state_dir()
    if state is None or not session_id or "/" in session_id or "\\" in session_id:
        return []
    from openprogram.state.store.record.record import folder_name
    from openprogram.state.store.session.files.placement import conversations_of, session_looks_present
    root = conversations_of(state / "projects")
    try:
        folder = (root / folder_name(session_id)).resolve()
        return [folder] if folder.is_relative_to(root.resolve()) and session_looks_present(folder) else []
    except (OSError, ValueError):
        return []


def _moved(raw: Path, session_id: str) -> Optional[Path]:
    """Where a file a conversation keeps is now, by the path a text named it with.

    The state directory may have moved, the record may name it without its
    folder (``files/<name>``), and a conversation of an earlier version had its
    files elsewhere: its record says which of ``files/`` each of them became.
    Only a path into this very conversation is followed, and only to a file
    inside its folder.
    """
    from openprogram.state.paths import get_state_dir
    from openprogram.state.store.record.files import HOME, is_stored_name
    from openprogram.state.store.record.record import id_of
    parts = raw.parts
    if any(parts[i:i + 2] == (".openprogram", "sessions") and parts[i + 2] != session_id for i in range(len(parts) - 2)):
        raise PermissionError(raw)      # the folder of another conversation, in the form before the last
    if any(part in {".", ".."} for part in parts):
        return None
    if len(parts) == 2 and parts[0] == "files" and is_stored_name(parts[1]):
        rest = parts
    elif parts and parts[0].startswith(HOME):
        rest = parts[1:]
    else:
        at = next((i for i in range(1, len(parts) - 1) if (parts[i] == session_id and parts[i - 1] in {"chats", "sessions"})
                   or (parts[i - 1] == "conversations" and id_of(parts[i]) == session_id)), None)
        if at is None or str(Path(*parts[:at])) in _places_now(str(get_state_dir())):
            return None     # it names the present place
        rest = parts[at + 1:]
    for folder in _session_repo_candidates(session_id):
        for converted in (True, False):
            try:
                if not converted and rest and renamed_by_windows(Path(*rest)):
                    return None     # Windows would open another file; the record was asked by the name as it was
                candidate = _was(folder, raw, rest) if converted else folder.joinpath(*rest)
                found = None if candidate is None else candidate.resolve()
                if found is not None and found.is_file():
                    if not found.is_relative_to(folder):
                        raise PermissionError(found)
                    return found
            except PermissionError:
                raise
            except (OSError, ValueError):
                continue
    return None


@functools.lru_cache(maxsize=4)
def _places_now(state: str) -> tuple[str, ...]:
    """The folder of all conversations, as it is written and without symbolic links."""
    from openprogram.state.store.session.files.placement import conversations_of
    folder = str(conversations_of(Path(state) / "projects"))
    return folder, os.path.realpath(folder)


def _was(folder: Path, raw: Path, rest: tuple[str, ...]) -> Optional[Path]:
    """The file in ``files/`` that stood at this path before the conversation was converted."""
    from openprogram.state.store.record.database import StoreError
    from openprogram.state.store.record.record import record_at
    record = record_at(folder)
    try:
        cells = record.read(lambda db: db.execute(
            "SELECT p.attrs FROM file f JOIN part p ON p.node=f.node AND p.type='file' WHERE f.name=?", (raw.name,)).fetchall())
    except (FileNotFoundError, StoreError):
        return None
    known = {about["file"]: tuple(Path(str(about.get("path"))).parts) for cell, in cells
             if (about := record.files.facts(cell)) and isinstance(about.get("file"), str)}
    same = {stored for stored, was in known.items() if was == raw.parts} or {
        stored for stored, was in known.items() if was[-len(rest):] == rest}
    return record.files.path(same.pop()) if len(same) == 1 else None


def resolve_session_attachment(
    path: str | os.PathLike,
    session_id: str | None,
    roots: Iterable[Path],
    *,
    allow_missing: bool = False,
) -> Optional[Path]:
    """``path`` resolved, when it lies in one of ``roots``; None otherwise.

    A path to where an earlier version kept a file of conversation
    ``session_id``, or one that names it without the folder, leads to where the
    conversation keeps that file now (:func:`_moved`), also while something
    lies at the old place.
    """
    path = drive_path(path)
    roots = tuple(roots)
    if session_id:
        try:
            moved = _moved(Path(os.path.expanduser(str(path))), session_id)
        except PermissionError:
            return None     # it leads out of the conversation
        except (OSError, ValueError):
            moved = None
        if moved is not None and resolve_within(moved, roots) == moved:
            return moved
    target = resolve_within(path, roots)
    return target if target is not None and (allow_missing or target.is_file()) else None


def kept_file(path: str | os.PathLike, session_id: str | None) -> Optional[Path]:
    """A file conversation ``session_id`` itself keeps (an attachment of a message), or None.

    It is on this computer also when the conversation works on another machine.
    """
    folders = _session_repo_candidates(session_id) if session_id else []
    return resolve_session_attachment(path, session_id, [folder / "files" for folder in folders]) if folders else None


#: The field of a conversation on another machine that names the files and folders of this computer attached to it by
#: their place, which are not copied: ``{absolute path: true}``. Only a message the owner sends from a client adds one.
ATTACHED_HERE = "attached_here"


def attached_here(path: str | os.PathLike, session_id: str | None) -> Optional[Path]:
    """What ``path`` names of the files and folders in ``ATTACHED_HERE``, or None."""
    attached = _session_meta(session_id).get(ATTACHED_HERE) if session_id else None
    if not isinstance(attached, dict) or not attached:
        return None
    return resolve_within(drive_path(path), [Path(str(place)).resolve() for place in attached])


def sendable_roots(session_id: str | None = None) -> list[Path]:
    """Directories the agent may send a file OUT of.

    Narrower than :func:`readable_roots` by design — this is the
    direction where a model names a path and the system reads it out to
    a chat platform, so it covers only the two places the agent's own
    work legitimately lands: the per-session workdir (its cwd, where
    ``write`` / ``image_generate`` / uploads put things) and the project
    the session is bound to. Not the OpenProgram checkout, not the other
    folders the conversation works in, not the inbound channel
    directories, not the rest of the state directory.

    A conversation with no project also gets the folder it works in (a
    :class:`WorkdirRoot`, so dot-folders and secrets stay out), but only
    while its replies stay in the owner's App: a conversation that
    delivers to a chat platform keeps the two places above, and the home
    folder is never readable out to WeChat or Telegram.
    """
    roots: list[Path] = list(_chats_roots(_state_dir()))
    roots.extend(_bound_project_dir(session_id))
    if session_id and not _delivers_to_channel(session_id):
        roots.extend(_conversation_workdir(session_id))
    return roots


def resolve_within(path: str | os.PathLike, roots: Iterable[Path]) -> Optional[Path]:
    """``path`` fully resolved, or ``None`` when it lands outside ``roots``
    or Windows would open another file by that name (``a`` for ``a.``).

    ``Path.resolve()`` runs FIRST so a symlink planted inside an allowed
    root cannot point the read at something outside it — containment is
    tested against the real target, never the name used to reach it.
    """
    try:
        named = os.path.expanduser(str(path))
        if renamed_by_windows(named):
            return None
        target = Path(named).resolve()
    except (OSError, ValueError):
        return None
    plain: set[Path] = set()
    guarded: list[WorkdirRoot] = []
    for root in roots:
        if isinstance(root, WorkdirRoot):
            guarded.append(root)
        else:
            plain.add(root)
    # By the folders above the target: their number is its depth, while there
    # is a root for every project.
    if target in plain or not plain.isdisjoint(target.parents):
        return target
    return target if any(root.admits(target) for root in guarded) else None
