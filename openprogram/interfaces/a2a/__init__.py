"""Agent2Agent (A2A v0.3/v1.0) server, streaming executor, client & discovery routes."""
from __future__ import annotations

# Each name loads its module on first use: the client's transport subclasses httpx's, which the Worker's routes need only to call out.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "A2AClient": ("client", "A2AClient"),
    "A2AClientError": ("client", "A2AClientError"),
    "A2AService": ("executor", "A2AService"),
    "get_a2a_service": ("executor", "get_a2a_service"),
    "reset_a2a_service": ("executor", "reset_a2a_service"),
    "set_a2a_task_handler": ("executor", "set_a2a_task_handler"),
    "A2A_PROTOCOL_VERSION": ("protocol", "A2A_PROTOCOL_VERSION"),
    "build_agent_card": ("protocol", "build_agent_card"),
    "extract_text_from_message": ("protocol", "extract_text_from_message"),
    "make_artifact_update_event": ("protocol", "make_artifact_update_event"),
    "make_status_update_event": ("protocol", "make_status_update_event"),
    "validate_a2a_message": ("protocol", "validate_a2a_message"),
    "register_a2a_routes": ("routes", "register"),
}


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(f".{target[0]}", __name__), target[1])
    globals()[name] = value
    return value

__all__ = [
    "A2AClient",
    "A2AClientError",
    "A2AService",
    "A2A_PROTOCOL_VERSION",
    "build_agent_card",
    "extract_text_from_message",
    "get_a2a_service",
    "make_artifact_update_event",
    "make_status_update_event",
    "register_a2a_routes",
    "reset_a2a_service",
    "set_a2a_task_handler",
    "validate_a2a_message",
]
