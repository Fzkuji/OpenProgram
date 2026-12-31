"""What the parts of ``SessionStore`` share: its errors, its rules for edges, and the modules they use.

A store keeps each conversation in one record (``conversations/<id>/record.sqlite``,
``openprogram/state/store/record``) and lists them from ``catalog.sqlite``. The
callers of the product work with ``Call`` nodes, message rows and session
fields; ``record_form.py`` and ``record_nodes.py`` translate.
"""


from __future__ import annotations


# Sibling modules (branches, index, messages, node_deletion, service,
# sessions, storage) read their dependencies as ``shared.<name>`` so a test
# can patch one seam (``shared.time``, ``shared.atomic_write_text``) for the
# whole store. Imports only they read carry ``noqa: F401``.
import atexit  # noqa: F401
import json  # noqa: F401
import logging
import os  # noqa: F401
import threading
import time  # noqa: F401
import uuid  # noqa: F401
from collections import OrderedDict  # noqa: F401
from contextvars import ContextVar
from contextlib import contextmanager  # noqa: F401
from pathlib import Path
from itertools import islice
from typing import TYPE_CHECKING, Any, Callable, Optional  # noqa: F401


_log = logging.getLogger(__name__)


class ReadOnlyStoreError(RuntimeError):
    """A store opened with ``read_only`` was asked to change something."""


class UnfinishedRewindError(RuntimeError):
    """A read-only store cannot show a conversation whose last rewind stopped half way."""


_REWIND_RECOVERY_SESSIONS: ContextVar[frozenset[tuple[object, str]]] = ContextVar(
    "openprogram_rewind_recovery_sessions", default=frozenset(),
)


from openprogram.state.store.session.nodes import Call, ROLE_CODE, ROLE_USER, ROLE_LLM, is_spawn_branch_root  # noqa: F401
from openprogram.host._platform.filesystem import remove_tree  # noqa: F401
from .._message_adapter import _msg_to_node, _node_to_msg, _node_to_outline, _row_to_session, _summary_to_msg  # noqa: F401
from openprogram.host._platform.atomic_file import atomic_write_text, read_text_with_retry  # noqa: F401
from ..change_notices import report_foreign_change  # noqa: F401
from ..files.session_state_file import SessionStateFile  # noqa: F401
from ..files.placement import is_deleted, iter_session_dirs, session_looks_present  # noqa: F401
from ..files.session_lock import (  # noqa: F401
    conversation_lock, remove_session_lock_files,
    session_interprocess_lock, stale_lock_files, sweep_lock_files,
)

if TYPE_CHECKING:
    from ..conversation import Conversation
    from .service import SessionStore


def _default_root() -> Path:
    """Root of the store: ``<state>/projects``. The conversations are beside it (``conversations_path``)."""
    from openprogram.state.store.project.layout import projects_root
    return projects_root()


def remove_unread_copies(folder: Path, *, kept_days: int = 30) -> None:
    """Delete what is in ``folder`` ``kept_days`` after its last write, and ``folder`` once it is empty.

    An earlier version committed the files of every turn to repositories there; nothing reads them.
    """
    try:
        for entry in list(folder.iterdir()):
            # A commit replaces the index, which changes the time of the folder it is in.
            written = max((path.stat().st_mtime for path in (entry, entry / ".git") if path.exists()), default=0.0)
            if time.time() - written <= kept_days * 86400:
                continue
            if entry.is_dir():
                remove_tree(entry, ignore_errors=True)
            else:
                entry.unlink()
        if not any(folder.iterdir()):
            folder.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        _log.warning("the unread file copies in %s were not all deleted", folder, exc_info=True)


def _projects_default_id_safe() -> str:
    """The default project id, without touching git. Used as a last
    resort when project resolution failed but we still want the meta to
    carry a project_id pointer."""
    try:
        from openprogram.state.store.project.project_store import DEFAULT_PROJECT_ID
        return DEFAULT_PROJECT_ID
    except ImportError as e:
        _log.debug("project_store unavailable, using literal default id: %s", e)
        return "default"


def _node_conv_predecessor(payload_or_call) -> Optional[str]:
    """Return the conv-chain predecessor of a node (or None).

    dag/overview.md: the edge is the top-level
    ``predecessor`` field — nowhere else.
    """
    if isinstance(payload_or_call, Call):
        return payload_or_call.predecessor or None
    return payload_or_call.get("predecessor") or None


class PredecessorMissingError(ValueError):
    """A ROOT-level conversational node was appended without a
    ``predecessor`` (dag/overview.md write invariant).

    Only the session's first node and spawn branch roots may open a
    new root; anything else would silently fork the session at ROOT.
    """

    def __init__(self, session_id: str, node_id: str):
        super().__init__(
            f"append without predecessor: session={session_id!r} "
            f"node={node_id!r} — ROOT-level conversational nodes must "
            "carry a predecessor (exceptions: session first node, "
            "spawn branch roots via SessionStore.spawn_branch)"
        )
        self.session_id = session_id
        self.node_id = node_id


def _is_hidden_context_node(node) -> bool:
    """``context/*`` machinery that stays out of chat/transcript views.

    §7 reserves the ``context/*`` name for nodes that record what the
    pipeline sent (``context/system_prompt``) rather than what was said.
    ``context/summary`` is deliberately NOT hidden: §8 makes it an
    ordinary chain member whose output is real conversation content
    standing in for the range it covers.
    """
    name = str(getattr(node, "name", "") or "")
    if not name.startswith("context/"):
        return False
    return name != "context/summary"


class BrokenPredecessorChainError(ValueError):
    """``get_branch`` hit a node with no ``predecessor`` that is not a
    legal branch terminus (spawn root / ROOT / session first node).
    No heuristics — broken data raises instead of being guessed at."""

    def __init__(self, session_id: str, node_id: str):
        super().__init__(
            f"broken predecessor chain: session={session_id!r} "
            f"node={node_id!r} has no predecessor and is not a spawn "
            "branch root, ROOT, or the session's first node"
        )
        self.session_id = session_id
        self.node_id = node_id


def _check_append_invariant(session_id: str, conversation: Conversation, node: Call,
                            predecessor: Optional[str],
                            caller: Optional[str]) -> None:
    """Raise ``PredecessorMissingError`` on an illegal ROOT-level append."""
    if node.role not in (ROLE_USER, ROLE_LLM):
        return
    if node.role == ROLE_USER and node.input is not None:
        return                       # ask_user answer node — a callee, not a turn
    if caller and caller != "ROOT":
        return                       # sub-call / spawn root (caller=spawning node)
    if predecessor:
        return
    meta = node.metadata or {}
    if meta.get("display") == "root":
        return                       # the ROOT node itself
    if is_spawn_branch_root(meta):
        return
    # §8: a summary node normally carries the predecessor of the first
    # node it covers and needs no exemption at all. The one legal
    # predecessor-less case is compacting from the very start of a
    # session, where the covered range begins at the first node — the
    # summary inherits its (empty) predecessor and becomes the new chain
    # terminus. ``k_`` clones no longer exist, so no exemption for them.
    if meta.get("covers_ids") is not None:
        return
    if not conversation.is_first_message(node):
        raise PredecessorMissingError(session_id, node.id)


def _node_caller(payload_or_call) -> Optional[str]:
    if isinstance(payload_or_call, Call):
        return payload_or_call.caller or None
    return payload_or_call.get("caller") or None


_default_lock = threading.Lock()


_default_store: Optional[SessionStore] = None


def default_store() -> SessionStore:
    from .service import SessionStore
    global _default_store
    if _default_store is None:
        with _default_lock:
            if _default_store is None:
                _default_store = SessionStore()
    return _default_store

