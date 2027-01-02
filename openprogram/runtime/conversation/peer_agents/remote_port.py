"""Ports connecting ``peer_agents.bus`` to higher layers without upward imports.

Cross-device session listing, reading, and message delivery live in
``openprogram.interfaces.server`` (paired computers), and multi-agent Room
rosters are registered when the Room coordinator initializes. Both sit above
or alongside this module and hand their implementations down here at startup.
"""
from __future__ import annotations

from collections.abc import Callable
import threading
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class RemoteBusPort(Protocol):
    """Cross-device transport port for ``<machine_id>:<target>`` bus operations."""

    def list_sessions(
        self,
        *,
        machine_id: str = "",
        harness: str = "",
        status: str = "",
        query: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        ...

    def read_session(
        self,
        machine_id: str,
        session_id: str,
        *,
        head_id: str = "",
        start_turn: int = 0,
        end_turn: int = 0,
        include_function_calls: bool = True,
        max_chars: int = 60000,
        find: str = "",
        around_message_id: str = "",
    ) -> str:
        ...

    def deliver(
        self,
        machine_id: str,
        target: str,
        *,
        message: str = "",
        caller: Any = None,
        notify_when_idle: bool = False,
        steer: bool = False,
        wait_for_reply: bool = False,
        timeout_seconds: int = 300,
    ) -> str:
        ...


@runtime_checkable
class RoomTargetResolver(Protocol):
    """Optional object protocol for Room ``@role`` / ``<room>:@<role>`` lookup."""

    def resolve_target(self, target: str, *, caller_session_id: str = "") -> Any:
        ...

    def session_in_any_room(self, session_id: str) -> bool:
        ...


_lock = threading.RLock()
_remote_port: RemoteBusPort | None = None
_room_resolver: Any = None
_room_membership_fn: Callable[[str], bool] | None = None


def register(port: RemoteBusPort) -> None:
    """Register the active cross-device bus port."""
    global _remote_port
    with _lock:
        _remote_port = port


def unregister(port: RemoteBusPort | None = None) -> None:
    """Clear the active cross-device bus port (when ``port`` matches or is None)."""
    global _remote_port
    with _lock:
        if port is None or _remote_port is port:
            _remote_port = None


def current() -> RemoteBusPort | None:
    """Return the registered cross-device bus port, or ``None`` when unavailable."""
    with _lock:
        return _remote_port


def register_room_resolver(
    resolver: Any,
    *,
    session_in_room: Callable[[str], bool] | None = None,
) -> None:
    """Register the Room ``@role`` resolver (callable or :class:`RoomTargetResolver`)."""
    global _room_resolver, _room_membership_fn
    with _lock:
        _room_resolver = resolver
        if session_in_room is not None:
            _room_membership_fn = session_in_room
        elif callable(getattr(resolver, "session_in_any_room", None)):
            _room_membership_fn = resolver.session_in_any_room


def unregister_room_resolver(resolver: Any = None) -> None:
    """Clear the Room ``@role`` resolver (when ``resolver`` matches or is None)."""
    global _room_resolver, _room_membership_fn
    with _lock:
        if resolver is None or _room_resolver is resolver:
            _room_resolver = None
            _room_membership_fn = None


def current_room_resolver() -> Any:
    """Return the registered Room resolver, or ``None``."""
    with _lock:
        return _room_resolver


def resolve_room_target(target: str, *, caller_session_id: str = "") -> Any:
    """Resolve ``@role`` or ``<room>:@<role>`` through the registered Room resolver.

    Returns ``None`` when no Room resolver is registered or the target matches no role.
    """
    with _lock:
        resolver = _room_resolver
    if resolver is None:
        return None
    method = getattr(resolver, "resolve_target", None)
    if callable(method):
        return method(target, caller_session_id=caller_session_id)
    if callable(resolver):
        try:
            return resolver(target, caller_session_id=caller_session_id)
        except TypeError:
            return resolver(target)
    return None


def session_in_any_room(session_id: str) -> bool:
    """Return True if ``session_id`` currently belongs to an active collaboration Room."""
    sid = (session_id or "").strip()
    if not sid:
        return False
    with _lock:
        checker = _room_membership_fn
        resolver = _room_resolver
    if callable(checker):
        return bool(checker(sid))
    method = getattr(resolver, "session_in_any_room", None)
    if callable(method):
        return bool(method(sid))
    return False


__all__ = [
    "RemoteBusPort",
    "RoomTargetResolver",
    "current",
    "current_room_resolver",
    "register",
    "register_room_resolver",
    "resolve_room_target",
    "session_in_any_room",
    "unregister",
    "unregister_room_resolver",
]
