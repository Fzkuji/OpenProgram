"""Multi-Agent Room, Shared Message Board, and Work Board tool family.

Exposes ``room_manage``, ``board_post``, ``board_read``, and ``work_item`` as
core ``@function`` tools and installs a zero-import lazy ``RoomTargetResolver``
on ``peer_agents.remote_port`` so ``@role`` addressing and ``session_in_any_room``
work before ``peer_agents.rooms`` is first invoked.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from openprogram.runtime.conversation.peer_agents import remote_port
from openprogram.state.paths import get_state_dir

from .room_tools import board_post, board_read, room_manage, work_item


class _LazyRoomResolver:
    """Zero-SQLite fast path until ``projects/`` exists on disk."""

    _is_openprogram_lazy_room_resolver = True

    def session_in_any_room(self, session_id: str) -> bool:
        if not (session_id or "").strip():
            return False
        if not (Path(get_state_dir()) / "projects").is_dir():
            return False
        from openprogram.runtime.conversation.peer_agents import rooms

        rooms.ensure_resolver_registered()
        return remote_port.session_in_any_room(session_id)

    def resolve_target(self, target: str, *, caller_session_id: str = "") -> Any:
        if not (Path(get_state_dir()) / "projects").is_dir():
            return None
        from openprogram.runtime.conversation.peer_agents import rooms

        rooms.ensure_resolver_registered()
        return remote_port.resolve_room_target(target, caller_session_id=caller_session_id)


if remote_port.current_room_resolver() is None:
    remote_port.register_room_resolver(_LazyRoomResolver())


__all__ = ["board_post", "board_read", "room_manage", "work_item"]
