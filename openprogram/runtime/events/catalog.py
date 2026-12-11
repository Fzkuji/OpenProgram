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
                "prompt_version": {"type": "string"},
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
    "execution.paused": {
        "version": EVENT_CATALOG_VERSION,
        "category": "execution",
        "description": "Emitted when a durable workflow execution pauses at a safe point or wait.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["execution_id"],
            "properties": {
                "execution_id": {"type": "string"},
                "session_id": {"type": "string"},
                "reason": {"type": "string"},
            },
        },
    },
    "execution.resumed": {
        "version": EVENT_CATALOG_VERSION,
        "category": "execution",
        "description": "Emitted when a paused execution resumes.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["execution_id"],
            "properties": {
                "execution_id": {"type": "string"},
                "session_id": {"type": "string"},
                "attempt_id": {"type": "string"},
            },
        },
    },
    "execution.completed": {
        "version": EVENT_CATALOG_VERSION,
        "category": "execution",
        "description": "Emitted when a durable workflow execution finishes cleanly.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["execution_id"],
            "properties": {
                "execution_id": {"type": "string"},
                "session_id": {"type": "string"},
                "status": {"type": "string"},
            },
        },
    },
    "execution.failed": {
        "version": EVENT_CATALOG_VERSION,
        "category": "execution",
        "description": "Emitted when a durable workflow execution fails.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["execution_id", "error"],
            "properties": {
                "execution_id": {"type": "string"},
                "session_id": {"type": "string"},
                "error": {"type": "string"},
            },
        },
    },
    "execution.forked": {
        "version": EVENT_CATALOG_VERSION,
        "category": "execution",
        "description": "Emitted when an execution is forked from a checkpoint for counterfactual branching.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["execution_id", "parent_execution_id"],
            "properties": {
                "execution_id": {"type": "string"},
                "parent_execution_id": {"type": "string"},
                "checkpoint_id": {"type": "string"},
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
    "approval.escalated": {
        "version": EVENT_CATALOG_VERSION,
        "category": "approval",
        "description": "Emitted when an unanswered approval wait escalates to the next notification tier.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["wait_id", "execution_id", "action"],
            "properties": {
                "action": {"type": "string"},
                "wait_id": {"type": "string"},
                "execution_id": {"type": "string"},
                "tier": {"type": "integer"},
                "channel": {"type": "string"},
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
    "eval.run.completed": {
        "version": EVENT_CATALOG_VERSION,
        "category": "eval",
        "description": "Emitted when an evaluation suite run completes.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["run_id", "suite_id"],
            "properties": {
                "run_id": {"type": "string"},
                "suite_id": {"type": "string"},
                "pass_rate": {"type": "number"},
            },
        },
    },
    "workspace.purged": {
        "version": EVENT_CATALOG_VERSION,
        "category": "compliance",
        "description": "Emitted when tenant workspace artifacts are purged or pseudonymized.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["workspace_id", "pseudonym"],
            "properties": {
                "workspace_id": {"type": "string"},
                "pseudonym": {"type": "string"},
                "dry_run": {"type": "boolean"},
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
    "webhook.test": {
        "version": EVENT_CATALOG_VERSION,
        "category": "system",
        "description": "Synthetic test delivery emitted when verifying webhook subscriptions.",
        "payload_schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["webhook_id"],
            "properties": {
                "webhook_id": {"type": "string"},
                "message": {"type": "string"},
            },
        },
    },
    "audit.entry": {
        "version": EVENT_CATALOG_VERSION,
        "category": "security",
        "description": "Emitted when a tamper-evident hash-chained audit entry is appended for SIEM forwarding.",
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
    "audit.entry_appended": {
        "version": EVENT_CATALOG_VERSION,
        "category": "security",
        "description": "Canonical alias for tamper-evident audit entry appends streamed to external SIEM endpoints.",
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
    """Render TypeScript interfaces for canonical webhook events and backend endpoints."""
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
