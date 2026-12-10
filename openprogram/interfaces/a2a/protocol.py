"""A2A v0.3/v1.0 AgentCard, Message, Artifact & SSE event schemas/helpers."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import secrets
from typing import Any

A2A_PROTOCOL_VERSION = "0.3.0"
_MAX_MESSAGE_TEXT_BYTES = 262_144
_MAX_PARTS = 32
_ALLOWED_ROLES = frozenset({"user", "agent"})


def _iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def build_agent_card(
    *,
    base_url: str,
    skills: list[dict[str, Any]] | None = None,
    extended: bool = False,
) -> dict[str, Any]:
    """Build an A2A v0.3/v1.0 compliant ``AgentCard`` payload."""
    base = str(base_url or "http://127.0.0.1:18100").rstrip("/")
    default_skills = [
        {
            "id": "openprogram.agent.execute",
            "name": "Agent Execution & Coding",
            "description": "Execute autonomous coding, analysis, and multi-tool agent tasks.",
            "tags": ["coding", "agents", "workflows", "tools"],
            "inputModes": ["text/plain", "application/json"],
            "outputModes": ["text/plain", "application/json"],
        },
        {
            "id": "openprogram.workflow.orchestrate",
            "name": "Durable DAG Workflows",
            "description": "Run checkpointed multi-step workflows, swarms, and semantic code intelligence.",
            "tags": ["workflows", "swarm", "code-graph"],
            "inputModes": ["text/plain", "application/json"],
            "outputModes": ["application/json", "text/plain"],
        },
    ]
    eff_skills = list(skills) if skills is not None else default_skills
    card: dict[str, Any] = {
        "name": "OpenProgram Agent Platform",
        "description": "Autonomous agent harness, durable workflows, sandbox execution & semantic code engine.",
        "url": f"{base}/a2a",
        "version": "1.0.0",
        "protocolVersion": A2A_PROTOCOL_VERSION,
        "provider": {
            "organization": "OpenProgram",
            "url": base,
        },
        "capabilities": {
            "streaming": True,
            "pushNotifications": True,
            "stateTransitionHistory": True,
        },
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "securitySchemes": {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT / opk_ / op_mcp_at_",
            },
            "oauth2": {
                "type": "oauth2",
                "flows": {
                    "authorizationCode": {
                        "authorizationUrl": f"{base}/oauth/authorize",
                        "tokenUrl": f"{base}/oauth/token",
                        "scopes": {
                            "a2a:read": "Read A2A tasks and extended agent card",
                            "a2a:invoke": "Invoke A2A messages, streaming tasks, and push notifications",
                        },
                    }
                },
            },
        },
        "security": [{"bearerAuth": []}, {"oauth2": ["a2a:invoke"]}],
        "supportsAuthenticatedExtendedCard": True,
        "skills": eff_skills,
    }
    if extended:
        card["extended"] = True
    return card


def validate_a2a_message(raw: Any) -> dict[str, Any]:
    """Validate and normalize an incoming A2A ``Message`` dictionary."""
    if not isinstance(raw, dict):
        raise ValueError("message must be an object")
    role = str(raw.get("role") or "user").strip().lower()
    if role not in _ALLOWED_ROLES:
        raise ValueError(f"invalid message role: {role!r}")
    parts_raw = raw.get("parts")
    if not isinstance(parts_raw, list) or not parts_raw:
        raise ValueError("message.parts must be a non-empty list")
    if len(parts_raw) > _MAX_PARTS:
        raise ValueError(f"message.parts exceeds maximum count {_MAX_PARTS}")

    total_message_bytes = 0
    clean_parts: list[dict[str, Any]] = []
    for item in parts_raw:
        if not isinstance(item, dict):
            raise ValueError("each message part must be an object")
        kind = str(item.get("kind") or item.get("type") or "").strip().lower()
        if not kind:
            if "text" in item:
                kind = "text"
            elif "data" in item:
                kind = "data"
            elif "file" in item:
                kind = "file"
        if kind == "text":
            txt = item.get("text")
            if not isinstance(txt, str):
                raise ValueError("text part requires a string 'text' field")
            part_bytes = len(txt.encode("utf-8"))
            if part_bytes > _MAX_MESSAGE_TEXT_BYTES:
                raise ValueError("message text part exceeds 256 KiB limit")
            total_message_bytes += part_bytes
            clean_parts.append({"kind": "text", "text": txt})
        elif kind == "data":
            data_val = item.get("data")
            if not isinstance(data_val, dict):
                raise ValueError("data part requires an object 'data' field")
            part_bytes = len(json.dumps(data_val, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if part_bytes > _MAX_MESSAGE_TEXT_BYTES:
                raise ValueError("message data part exceeds 256 KiB limit")
            total_message_bytes += part_bytes
            clean_parts.append({"kind": "data", "data": dict(data_val)})
        elif kind == "file":
            file_obj = item.get("file")
            if not isinstance(file_obj, dict):
                raise ValueError("file part requires an object 'file' field")
            part_bytes = len(json.dumps(file_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if part_bytes > _MAX_MESSAGE_TEXT_BYTES:
                raise ValueError("message file part exceeds 256 KiB limit")
            total_message_bytes += part_bytes
            clean_parts.append({"kind": "file", "file": dict(file_obj)})
        else:
            raise ValueError(f"unsupported A2A part kind: {kind!r}")
        if total_message_bytes > 524_288:
            raise ValueError("message payload exceeds 512 KiB total limit")

    msg_id = str(raw.get("messageId") or "").strip() or f"msg_{secrets.token_urlsafe(10)}"
    out: dict[str, Any] = {
        "kind": "message",
        "messageId": msg_id,
        "role": role,
        "parts": clean_parts,
    }
    if isinstance(raw.get("contextId"), str) and raw["contextId"].strip():
        out["contextId"] = raw["contextId"].strip()
    if isinstance(raw.get("taskId"), str) and raw["taskId"].strip():
        out["taskId"] = raw["taskId"].strip()
    return out


def extract_text_from_message(message: dict[str, Any]) -> str:
    """Extract joined text from validated A2A message parts."""
    chunks: list[str] = []
    for part in message.get("parts") or ():
        if isinstance(part, dict) and part.get("kind") == "text" and isinstance(part.get("text"), str):
            chunks.append(part["text"])
    return "\n".join(chunks)


def make_status_update_event(
    task_id: str,
    context_id: str,
    state: str,
    *,
    message: dict[str, Any] | None = None,
    final: bool = False,
) -> dict[str, Any]:
    status: dict[str, Any] = {"state": state, "timestamp": _iso_utc()}
    if message is not None:
        status["message"] = message
    return {
        "kind": "status-update",
        "taskId": task_id,
        "contextId": context_id,
        "status": status,
        "final": bool(final),
    }


def make_artifact_update_event(
    task_id: str,
    context_id: str,
    artifact: dict[str, Any],
    *,
    append: bool = False,
    last_chunk: bool = True,
) -> dict[str, Any]:
    return {
        "kind": "artifact-update",
        "taskId": task_id,
        "contextId": context_id,
        "artifact": artifact,
        "append": bool(append),
        "lastChunk": bool(last_chunk),
    }


__all__ = [
    "A2A_PROTOCOL_VERSION",
    "build_agent_card",
    "extract_text_from_message",
    "make_artifact_update_event",
    "make_status_update_event",
    "validate_a2a_message",
]
