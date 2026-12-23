"""Runtime-owned speaker attribution and two-tier authorization.

The authority record itself (its fields, the schema stamp, the fixed
tier-capability table and the check against it) is stored data and lives
in :mod:`openprogram.state.authority`. This module builds on it: the
owner identity and the authority constructors that need it. It knows no
tool names; :mod:`openprogram.runtime.permissions.tool_authority` maps a
tool call onto one capability and decides it with this table.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import publish_new_file
from openprogram.state.authority import LOCAL_OWNER_SPEAKER, normalize_authority, sanitize_speaker_display


class AuthorityError(RuntimeError):
    pass


_OWNER_RE = re.compile(r"^owner/install/[0-9a-f]{16}$")
_MCP_CLIENT_RE = re.compile(r"^[0-9a-f]{16}$")
_owner_cache: dict[Path, str] = {}
_owner_lock = threading.Lock()


def _owner_path() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir()) / "owner.json"


def _read_owner(path: Path) -> str:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuthorityError(f"owner identity is unreadable: {path}") from exc
    principal = value.get("principal_id") if isinstance(value, dict) else None
    if not isinstance(principal, str) or not _OWNER_RE.fullmatch(principal):
        raise AuthorityError(f"owner identity is invalid: {path}")
    return principal


def owner_principal_id() -> str:
    """Return the stable per-profile owner principal, creating it once."""
    path = _owner_path()
    with _owner_lock:
        cached = _owner_cache.get(path)
        if cached is not None:
            return cached
        if path.exists():
            principal = _read_owner(path)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            principal = f"owner/install/{uuid.uuid4().hex[:16]}"
            payload = json.dumps(
                {"version": 1, "principal_id": principal},
                ensure_ascii=False,
                indent=2,
            ) + "\n"
            # Written whole beside the target, then published: that fails when
            # another process got there first, and a reader never sees the
            # file before its content.
            draft = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.chmod(draft, 0o600)
                publish_new_file(draft, path)
            except FileExistsError:
                principal = _read_owner(path)
            finally:
                draft.unlink(missing_ok=True)
        _owner_cache[path] = principal
        return principal


def _reset_owner_cache_for_tests() -> None:
    _owner_cache.clear()


def owner_authority(principal_id: str) -> dict[str, Any]:
    """Build owner authority for one validated installation principal."""
    if not _OWNER_RE.fullmatch(str(principal_id)):
        raise AuthorityError("owner principal ID is invalid")
    return {
        "speaker_kind": "owner",
        "speaker_id": LOCAL_OWNER_SPEAKER,
        "speaker_display": "Owner",
        "principal_id": str(principal_id),
        "authority_tier": "owner",
        "interaction": "interactive",
    }


def local_owner_authority() -> dict[str, Any]:
    return owner_authority(owner_principal_id())


_process_owner: str | None = None


def process_owner_principal_id() -> str:
    """The owner principal of a run that belongs to no profile.

    A host that imports the package and runs a function with its own model
    client is the owner of that run, and no profile is involved: the
    principal is drawn once per process and never stored, so the run reads
    and creates nothing under the profile directory. It equals no profile's
    owner, so what a profile keeps for its owner (schedules, approvals,
    updates) stays closed to it.
    """
    global _process_owner
    with _owner_lock:
        if _process_owner is None:
            _process_owner = f"owner/install/{uuid.uuid4().hex[:16]}"
        return _process_owner


def standalone_owner_authority(*, profile_model: bool) -> dict[str, Any]:
    """Owner authority for a run nobody sent a turn request for.

    ``profile_model`` says the run is on a model built from the profile's
    providers and credentials, so it is the profile owner's. Until a run
    uses one it is owned by the process: a host that brings its own model
    client (``Runtime(call=...)``), wherever it creates it, never opens a
    profile to find out who the owner is.
    """
    if profile_model:
        return local_owner_authority()
    return owner_authority(process_owner_principal_id())


def paired_channel_authority(
    channel: str,
    account_id: str,
    user_id: str,
    user_display: str,
) -> dict[str, Any]:
    if not all(str(value).strip() for value in (channel, account_id, user_id)):
        raise AuthorityError("paired authority requires platform stable IDs")
    # Preserve the channel-provided stable ID byte-for-byte. Source v2 owns
    # its existing percent-encoding and framing contract downstream.
    speaker_id = str(user_id)
    return {
        "speaker_kind": "human",
        "speaker_id": speaker_id,
        "speaker_display": sanitize_speaker_display(
            str(user_display or user_id)
        ),
        "principal_id": owner_principal_id(),
        "authority_tier": "paired",
        "interaction": "non-interactive",
    }


def channel_owner_authority(
    channel: str,
    account_id: str,
    user_id: str,
    user_display: str,
) -> dict[str, Any]:
    """A chat-channel sender the owner treats as themselves.

    Used for a bound contact while the account's ``sender_access`` setting
    is ``owner``, in a direct message or on a group's full-access list: the
    turn gets the owner's tier and approvals, exactly as a turn typed in
    the local UI, while the speaker fields keep naming the platform sender
    so the transcript and the model still see who spoke.
    """
    if not all(str(value).strip() for value in (channel, account_id, user_id)):
        raise AuthorityError("channel owner authority requires platform stable IDs")
    return {
        "speaker_kind": "owner",
        "speaker_id": str(user_id),
        "speaker_display": sanitize_speaker_display(
            str(user_display or user_id)
        ),
        "principal_id": owner_principal_id(),
        "authority_tier": "owner",
        "interaction": "interactive",
    }


def mcp_client_authority(client_id: str) -> dict[str, Any]:
    """Build fixed paired authority for one credential-derived MCP client."""
    if not isinstance(client_id, str) or not _MCP_CLIENT_RE.fullmatch(client_id):
        raise AuthorityError("MCP client ID is invalid")
    return {
        "speaker_kind": "client",
        "speaker_id": f"mcp/{client_id}",
        "speaker_display": "MCP client",
        "principal_id": owner_principal_id(),
        "authority_tier": "paired",
        "interaction": "non-interactive",
    }


def mesh_peer_authority(node_id: str, display: str) -> dict[str, Any]:
    """A paired computer the owner has not let act for them here.

    A paired computer acts with the owner's authority only while it holds
    ``mesh_state.OWNER_AUTHORITY_PERMISSION``. Without it, a message it sends
    still starts a turn, with the tier a paired chat-channel sender has: the
    turn answers and reads the conversation's memory, and it reads no file,
    writes none and runs nothing.
    """
    if not str(node_id or "").strip():
        raise AuthorityError("mesh peer authority requires the peer's node ID")
    return {
        "speaker_kind": "human",
        "speaker_id": f"mesh/{node_id}",
        "speaker_display": sanitize_speaker_display(str(display or node_id)),
        "principal_id": owner_principal_id(),
        "authority_tier": "paired",
        "interaction": "non-interactive",
    }


# The paired computer the running request is served for, when it may not act
# as the owner here: its node id and display name. Unset for the owner's own
# requests and for a paired computer that holds the owner's authority.
_restricted_mesh_peer: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "openprogram_restricted_mesh_peer", default=None)


def serve_mesh_peer(node_id: str, display: str, *, as_owner: bool) -> contextvars.Token:
    """Say which paired computer the rest of this task is served for.

    Every place that authenticates a paired computer's request calls this
    before it handles the request; :func:`release_mesh_peer` takes it back.
    """
    return _restricted_mesh_peer.set(None if as_owner else (str(node_id), str(display or node_id)))


def release_mesh_peer(token: contextvars.Token) -> None:
    _restricted_mesh_peer.reset(token)


def restricted_mesh_peer_authority() -> dict[str, Any] | None:
    """The authority of a turn this request starts when a paired computer
    without the owner's authority sent it; ``None`` for every other request."""
    peer = _restricted_mesh_peer.get()
    return mesh_peer_authority(*peer) if peer is not None else None


def authority_from_message(session_id: str, message_id: str) -> dict[str, Any]:
    """Read authority persisted on a turn node; no ambient identity fallback."""
    if not session_id or not message_id:
        return {}
    try:
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        row = _message(db, session_id, str(message_id)) or {}
        authority = normalize_authority(row)
        if authority or not row.get("predecessor"):
            return authority
        return normalize_authority(_message(db, session_id, str(row["predecessor"])) or {})
    except Exception:
        return {}


def _message(db: Any, session_id: str, message_id: str) -> dict[str, Any] | None:
    """One message of the conversation; None when it is not there or a rewind hides it."""
    return next(iter(db.get_messages_by_id(session_id, [message_id])), None) if message_id else None


def turn_origin(session_id: str, turn_id: str) -> tuple[str, dict[str, Any]]:
    """The message that asked for the turn ``turn_id`` runs in, with its authority.

    A tool call runs under the assistant reply's id, and the reply carries
    the runtime's own non-interactive authority. What a tool may do on the
    caller's behalf, and which message memory cites as the request, comes
    from the message the reply answers: its predecessor. A turn id that is
    not a reply (a sub-agent prompt, a merge anchor) stands for itself, so
    a turn the runtime started keeps the runtime's authority.
    """
    if not session_id or not turn_id:
        return str(turn_id or ""), {}
    try:
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        row = _message(db, session_id, str(turn_id))
        asked = (_message(db, session_id, str(row.get("predecessor") or ""))
                 if row is not None and row.get("role") == "assistant" else None)
    except Exception:
        return str(turn_id), {}
    if asked is not None:
        return str(asked["id"]), normalize_authority(asked)
    return str(turn_id), authority_from_message(session_id, str(turn_id))


__all__ = [
    "AuthorityError",
    "owner_principal_id",
    "owner_authority",
    "local_owner_authority",
    "process_owner_principal_id",
    "standalone_owner_authority",
    "channel_owner_authority",
    "paired_channel_authority",
    "mcp_client_authority",
    "mesh_peer_authority",
    "serve_mesh_peer",
    "release_mesh_peer",
    "restricted_mesh_peer_authority",
    "authority_from_message",
    "turn_origin",
]
