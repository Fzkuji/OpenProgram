"""Canonical Webhook/SSE Event Catalog JSON Schema & TypeScript Contract Generator."""
from __future__ import annotations

from typing import Any, Mapping

EVENT_CATALOG_VERSION = "2026-01"

EVENT_CATALOG: dict[str, dict[str, Any]] = {
    "turn.start": {
        "version": EVENT_CATALOG_VERSION,
        "category": "turn",
        "description": "Emitted when an agent turn begins inside a conversation.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["session_id", "assistant_msg_id"],
            "properties": {
                "session_id": {"type": "string"},
                "user_msg_id": {"type": "string"},
                "assistant_msg_id": {"type": "string"},
                "trace_id": {"type": "string"},
            },
        },
    },
    "turn.end": {
        "version": EVENT_CATALOG_VERSION,
        "category": "turn",
        "description": "Emitted when an agent turn completes successfully.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["session_id", "assistant_msg_id"],
            "properties": {
                "session_id": {"type": "string"},
                "assistant_msg_id": {"type": "string"},
                "usage": {"type": "object"},
            },
        },
    },
    "turn.failed": {
        "version": EVENT_CATALOG_VERSION,
        "category": "turn",
        "description": "Emitted when an agent turn aborts with an error.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["session_id", "error_type"],
            "properties": {
                "session_id": {"type": "string"},
                "assistant_msg_id": {"type": "string"},
                "error_type": {"type": "string"},
                "error": {"type": "string"},
            },
        },
    },
    "question.asked": {
        "version": EVENT_CATALOG_VERSION,
        "category": "approval",
        "description": "Emitted when an agent requests human input or tool approval.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["id", "execution_id"],
            "properties": {
                "id": {"type": "string"},
                "execution_id": {"type": "string"},
                "session_id": {"type": "string"},
                "kind": {"type": "string"},
                "prompt": {"type": "string"},
            },
        },
    },
    "approval.decided": {
        "version": EVENT_CATALOG_VERSION,
        "category": "approval",
        "description": "Emitted when an approval wait is resolved or declined.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["wait_id", "decision"],
            "properties": {
                "wait_id": {"type": "string"},
                "execution_id": {"type": "string"},
                "decision": {"type": "string"},
                "scope": {"type": "string"},
            },
        },
    },
    "secret.rotated": {
        "version": EVENT_CATALOG_VERSION,
        "category": "security",
        "description": "Emitted when an encrypted runtime secret in the vault is rotated or updated.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["scope_type", "scope_id", "name"],
            "properties": {
                "scope_type": {"type": "string"},
                "scope_id": {"type": "string"},
                "name": {"type": "string"},
                "version": {"type": "integer"},
            },
        },
    },
    "audit.entry": {
        "version": EVENT_CATALOG_VERSION,
        "category": "security",
        "description": "Emitted when a tamper-evident hash-chained audit entry is appended.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["seq", "event_id", "category", "action", "outcome"],
            "properties": {
                "seq": {"type": "integer"},
                "event_id": {"type": "string"},
                "ts": {"type": "number"},
                "category": {"type": "string"},
                "action": {"type": "string"},
                "actor_principal": {"type": "string"},
                "workspace_id": {"type": "string"},
                "resource": {"type": "string"},
                "outcome": {"type": "string"},
                "entry_hash": {"type": "string"},
            },
        },
    },
}

_JSON_TO_TS = {
    "string": "string",
    "integer": "number",
    "number": "number",
    "boolean": "boolean",
    "object": "Record<string, unknown>",
    "array": "unknown[]",
}


def get_event_catalog() -> dict[str, Any]:
    """Return the versioned event catalog JSON Schema registry."""
    return {
        "version": EVENT_CATALOG_VERSION,
        "events": EVENT_CATALOG,
    }


def validate_event_payload(event_type: str, payload: Mapping[str, Any]) -> list[str]:
    """Validate ``payload`` against the registered schema for ``event_type``."""
    spec = EVENT_CATALOG.get(str(event_type or "").strip())
    if spec is None:
        return [f"unknown_event_type:{event_type}"]
    if not isinstance(payload, Mapping):
        return ["payload_must_be_object"]
    schema = spec["payload_schema"]
    errors: list[str] = []
    for req in schema.get("required") or ():
        if req not in payload or payload.get(req) is None:
            errors.append(f"missing_required_field:{req}")
    props = schema.get("properties") or {}
    for field_name, field_spec in props.items():
        if field_name not in payload or payload[field_name] is None:
            continue
        expected = field_spec.get("type")
        val = payload[field_name]
        if expected == "string" and not isinstance(val, str):
            errors.append(f"invalid_type:{field_name}:expected_string")
        elif expected == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            errors.append(f"invalid_type:{field_name}:expected_integer")
        elif expected == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            errors.append(f"invalid_type:{field_name}:expected_number")
        elif expected == "boolean" and not isinstance(val, bool):
            errors.append(f"invalid_type:{field_name}:expected_boolean")
        elif expected == "object" and not isinstance(val, Mapping):
            errors.append(f"invalid_type:{field_name}:expected_object")
    return errors


def _pascal_name(event_type: str) -> str:
    parts = [p for p in event_type.replace("-", "_").split(".") if p]
    return "".join(seg.title().replace("_", "") for seg in parts) + "Payload"


def render_typescript_contracts(openapi_schema: Mapping[str, Any] | None = None) -> str:
    """Render TypeScript interfaces for canonical events and backend endpoints."""
    lines: list[str] = [
        f"// Auto-generated OpenProgram Backend TypeScript Contracts (catalog v{EVENT_CATALOG_VERSION})",
        "",
        "export interface OpenProgramWebhookEnvelope<T extends keyof OpenProgramEventMap = keyof OpenProgramEventMap> {",
        "  event_id: string;",
        "  event_type: T;",
        "  timestamp: number;",
        "  workspace_id?: string | null;",
        "  payload: OpenProgramEventMap[T];",
        "}",
        "",
    ]
    map_entries: list[str] = []
    for ev_name, spec in sorted(EVENT_CATALOG.items()):
        iface_name = _pascal_name(ev_name)
        schema = spec["payload_schema"]
        req_fields = set(schema.get("required") or ())
        lines.append(f"/** {spec['description']} */")
        lines.append(f"export interface {iface_name} {{")
        for prop, pspec in (schema.get("properties") or {}).items():
            ts_type = _JSON_TO_TS.get(str(pspec.get("type") or ""), "unknown")
            opt = "" if prop in req_fields else "?"
            lines.append(f"  {prop}{opt}: {ts_type};")
        lines.append("}")
        lines.append("")
        map_entries.append(f'  "{ev_name}": {iface_name};')

    lines.append("export interface OpenProgramEventMap {")
    lines.extend(map_entries)
    lines.append("}")
    lines.append("")
    lines.extend([
        "export interface ComplianceEvidenceBundle {",
        "  evidence: Record<string, unknown>;",
        "  signature: { alg: string; key_id: string; payload_sha256: string; hmac_sha256: string };",
        "}",
        "",
    ])

    if isinstance(openapi_schema, Mapping):
        paths = openapi_schema.get("paths")
        if isinstance(paths, Mapping) and paths:
            lines.append("export type OpenProgramAPIPath =")
            sorted_paths = sorted(str(p) for p in paths.keys())
            for idx, p in enumerate(sorted_paths):
                end = ";" if idx == len(sorted_paths) - 1 else ""
                lines.append(f'  | "{p}"{end}')
            lines.append("")

    return "\n".join(lines)


__all__ = [
    "EVENT_CATALOG",
    "EVENT_CATALOG_VERSION",
    "get_event_catalog",
    "render_typescript_contracts",
    "validate_event_payload",
]
