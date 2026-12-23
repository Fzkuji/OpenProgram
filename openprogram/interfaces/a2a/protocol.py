"""A2A v0.3/v1.0 AgentCard, Message, Artifact & SSE event schemas/helpers."""
from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timezone
import hashlib
import hmac
import json
import secrets
from typing import Any

A2A_PROTOCOL_VERSION = "0.3.0"
SUPPORTED_A2A_VERSIONS: tuple[str, ...] = ("0.3.0", "1.0.0")
_MAX_MESSAGE_TEXT_BYTES = 262_144
_MAX_PARTS = 32
_ALLOWED_ROLES = frozenset({"user", "agent"})
_MAX_AGENT_CARD_SKILLS = 32


def _iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _discover_dynamic_skills() -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        from openprogram.extensions.skills.loader import offered_skills

        for sk in offered_skills():
            name = str(getattr(sk, "name", "") or "").strip()
            if not name:
                continue
            desc = str(getattr(sk, "description", "") or f"Execute skill {name}").strip()
            cat = str(getattr(sk, "category", "") or "skill").strip()
            discovered.append(
                {
                    "id": f"skill.{name}",
                    "name": f"Skill: {name}",
                    "description": desc[:240],
                    "tags": ["skill", cat],
                    "inputModes": ["text/plain", "application/json"],
                    "outputModes": ["text/plain", "application/json"],
                }
            )
            if len(discovered) >= _MAX_AGENT_CARD_SKILLS - 4:
                break
    with contextlib.suppress(Exception):
        from openprogram.models.gateway.agents import detected

        for ag in detected():
            ag_id = str(getattr(ag, "id", "") or "").strip()
            ag_name = str(getattr(ag, "name", ag_id) or ag_id).strip()
            if not ag_id:
                continue
            discovered.append(
                {
                    "id": f"agent.{ag_id}",
                    "name": ag_name,
                    "description": f"Local detected agent runtime: {ag_name}",
                    "tags": ["agent", ag_id],
                    "inputModes": ["text/plain"],
                    "outputModes": ["text/plain"],
                }
            )
            if len(discovered) >= _MAX_AGENT_CARD_SKILLS:
                break
    return discovered


def build_agent_card(
    *,
    base_url: str,
    skills: list[dict[str, Any]] | None = None,
    extended: bool = False,
    protocol_version: str | None = None,
) -> dict[str, Any]:
    """Build an A2A v0.3/v1.0 compliant ``AgentCard`` payload."""
    base = str(base_url or "http://127.0.0.1:18100").rstrip("/")
    eff_proto = negotiate_a2a_version(protocol_version)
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
    if skills is not None:
        eff_skills = list(skills)
    else:
        seen_ids = {s["id"] for s in default_skills}
        eff_skills = list(default_skills)
        for item in _discover_dynamic_skills():
            sid = item["id"]
            if sid not in seen_ids:
                seen_ids.add(sid)
                eff_skills.append(item)
            if len(eff_skills) >= _MAX_AGENT_CARD_SKILLS:
                break
    card: dict[str, Any] = {
        "name": "OpenProgram Agent Platform",
        "description": "Autonomous agent harness, durable workflows, sandbox execution & semantic code engine.",
        "url": f"{base}/a2a",
        "version": "1.0.0",
        "protocolVersion": eff_proto,
        "supportedInterfaces": [
            {
                "url": f"{base}/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            },
            {
                "url": f"{base}/api/a2a",
                "protocolBinding": "HTTP+JSON",
                "protocolVersion": "1.0",
            },
        ],
        "provider": {
            "organization": "OpenProgram",
            "url": base,
        },
        "capabilities": {
            "streaming": True,
            "pushNotifications": True,
            "stateTransitionHistory": True,
            "extendedAgentCard": True,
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


def negotiate_a2a_version(requested: str | None = None) -> str:
    """Negotiate requested A2A protocol version, defaulting cleanly to ``A2A_PROTOCOL_VERSION``."""
    raw = str(requested or "").strip()
    if raw in SUPPORTED_A2A_VERSIONS:
        return raw
    if raw.startswith("1."):
        return "1.0.0"
    if raw.startswith("0."):
        return "0.3.0"
    return A2A_PROTOCOL_VERSION


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def sign_agent_card(card: dict[str, Any], *, hmac_secret: bytes) -> dict[str, Any]:
    """Return a copy of ``card`` carrying an A2A v1.0 HS256 JWS ``signatures`` entry."""
    if not isinstance(hmac_secret, (bytes, bytearray)) or not hmac_secret:
        raise ValueError("non-empty hmac_secret is required to sign an AgentCard")
    body_doc = {k: v for k, v in card.items() if k != "signatures"}
    protected = _b64u(json.dumps({"alg": "HS256", "typ": "JWS"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64u(json.dumps(body_doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = f"{protected}.{payload}".encode("ascii")
    sig = _b64u(hmac.new(bytes(hmac_secret), signing_input, hashlib.sha256).digest())
    return {
        **body_doc,
        "signatures": [{"protected": protected, "signature": sig}],
    }


def verify_agent_card_jws(card: dict[str, Any], *, hmac_secret: bytes) -> bool:
    """Verify the HS256 JWS ``signatures`` entry on an A2A v1.0 AgentCard."""
    if not isinstance(hmac_secret, (bytes, bytearray)) or not hmac_secret:
        return False
    sigs = card.get("signatures")
    if not isinstance(sigs, list) or not sigs:
        return False
    body_doc = {k: v for k, v in card.items() if k != "signatures"}
    payload = _b64u(json.dumps(body_doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    for item in sigs:
        if not isinstance(item, dict):
            continue
        protected = str(item.get("protected") or "")
        sig = str(item.get("signature") or "")
        if not protected or not sig:
            continue
        try:
            hdr = json.loads(_b64u_decode(protected).decode("utf-8"))
        except Exception:
            continue
        if not isinstance(hdr, dict) or hdr.get("alg") != "HS256":
            continue
        signing_input = f"{protected}.{payload}".encode("ascii")
        expected = _b64u(hmac.new(hmac_secret, signing_input, hashlib.sha256).digest())
        if hmac.compare_digest(sig, expected):
            return True
    return False


__all__ = [
    "A2A_PROTOCOL_VERSION",
    "SUPPORTED_A2A_VERSIONS",
    "build_agent_card",
    "extract_text_from_message",
    "make_artifact_update_event",
    "make_status_update_event",
    "negotiate_a2a_version",
    "sign_agent_card",
    "validate_a2a_message",
    "verify_agent_card_jws",
]
