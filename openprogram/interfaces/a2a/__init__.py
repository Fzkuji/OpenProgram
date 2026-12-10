"""Agent2Agent (A2A v0.3/v1.0) server, streaming executor, client & discovery routes."""
from __future__ import annotations

from openprogram.interfaces.a2a.client import A2AClient, A2AClientError
from openprogram.interfaces.a2a.executor import (
    A2AService,
    get_a2a_service,
    reset_a2a_service,
    set_a2a_task_handler,
)
from openprogram.interfaces.a2a.protocol import (
    A2A_PROTOCOL_VERSION,
    build_agent_card,
    extract_text_from_message,
    make_artifact_update_event,
    make_status_update_event,
    validate_a2a_message,
)
from openprogram.interfaces.a2a.routes import register as register_a2a_routes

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
