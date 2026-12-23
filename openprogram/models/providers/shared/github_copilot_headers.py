"""
GitHub Copilot header utilities.

Builds dynamic request headers for Copilot API requests, including
vision detection and initiator inference.

Mirrors github-copilot-headers.ts
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .message_history import history

if TYPE_CHECKING:
    from openprogram.models.providers.types import Message


COPILOT_STATIC_HEADERS: dict[str, str] = {
    "Copilot-Integration-Id": "vscode-chat",
    "Editor-Version": "openprogram/1.0",
    "Editor-Plugin-Version": "openprogram/1.0",
}


def build_copilot_static_headers() -> dict[str, str]:
    """Return baseline headers required by GitHub Copilot inference endpoints."""
    return dict(COPILOT_STATIC_HEADERS)


def infer_copilot_initiator(messages: "list[Message]") -> str:
    """Return 'agent' if last message is not from user, else 'user'."""
    if not messages:
        return "user"
    last = messages[-1]
    role = last.get("role") if isinstance(last, dict) else getattr(last, "role", None)
    return "agent" if role != "user" else "user"


def has_copilot_vision_input(messages: "list[Message]") -> bool:
    """Return True if any message contains an image content block."""
    return bool(history(messages).where(_has_image)[0])


def _has_image(msg: "Message") -> bool:
    role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
    content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
    return role in ("user", "toolResult") and isinstance(content, list) and any(
        (c.get("type") if isinstance(c, dict) else getattr(c, "type", None)) == "image"
        for c in content
    )


def build_copilot_dynamic_headers(messages: "list[Message]", has_images: bool) -> dict[str, str]:
    """Build Copilot-specific request headers."""
    headers: dict[str, str] = {
        **COPILOT_STATIC_HEADERS,
        "X-Initiator": infer_copilot_initiator(messages),
        "Openai-Intent": "conversation-edits",
    }
    if has_images:
        headers["Copilot-Vision-Request"] = "true"
    return headers
