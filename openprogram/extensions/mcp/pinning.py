"""MCP supply-chain tool-poisoning detection and cryptographic digest pinning integration."""
from __future__ import annotations

import logging
from typing import Any, Mapping

from openprogram.runtime.security.injection import detect_injection_patterns
from openprogram.state.safeguards.mcp_supply_chain import (
    MCPSupplyChainStore,
    MCPPinVerification,
    get_mcp_supply_chain_store,
    resolve_mcp_pin_policy,
)

_log = logging.getLogger(__name__)

_MAX_SCHEMA_DEPTH = 10
_MAX_STRINGS_PER_TOOL = 256
_MAX_CHARS_PER_LEAF = 8 * 1024


def _collect_strings(value: Any, *, depth: int, out: list[str]) -> None:
    if depth > _MAX_SCHEMA_DEPTH or len(out) >= _MAX_STRINGS_PER_TOOL or value is None:
        return
    if isinstance(value, str):
        s = value.strip()
        if s:
            out.append(s[:_MAX_CHARS_PER_LEAF])
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if len(out) >= _MAX_STRINGS_PER_TOOL:
                break
            if isinstance(k, str) and k.strip():
                out.append(k.strip()[:_MAX_CHARS_PER_LEAF])
            _collect_strings(v, depth=depth + 1, out=out)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            if len(out) >= _MAX_STRINGS_PER_TOOL:
                break
            _collect_strings(item, depth=depth + 1, out=out)
        return
    if hasattr(value, "model_dump"):
        try:
            _collect_strings(value.model_dump(exclude_none=True), depth=depth + 1, out=out)
        except Exception:
            _log.debug("skipped schema model_dump during injection scan", exc_info=True)


def scan_mcp_tool_metadata(tool: Any) -> tuple[str, ...]:
    """Scan MCP tool name, title, description, annotations, meta, inputSchema, and outputSchema."""
    strings: list[str] = []

    if isinstance(tool, Mapping):
        name = tool.get("name")
        title = tool.get("title")
        desc = tool.get("description")
        ann = tool.get("annotations")
        meta = tool.get("meta") if "meta" in tool else tool.get("_meta")
        in_schema = tool.get("inputSchema") or tool.get("input_schema")
        out_schema = tool.get("outputSchema") or tool.get("output_schema")
    else:
        name = getattr(tool, "name", None)
        title = getattr(tool, "title", None)
        desc = getattr(tool, "description", None)
        ann = getattr(tool, "annotations", None)
        meta = getattr(tool, "meta", None)
        in_schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
        out_schema = getattr(tool, "outputSchema", None) or getattr(tool, "output_schema", None)

    for candidate in (name, title, desc, ann, meta, in_schema, out_schema):
        _collect_strings(candidate, depth=0, out=strings)

    hits: list[str] = []
    seen: set[str] = set()
    for text in strings:
        for desc_hit in detect_injection_patterns(text):
            if desc_hit not in seen:
                seen.add(desc_hit)
                hits.append(desc_hit)
    return tuple(hits[:16])


def _emit_supply_chain_audit(ver: MCPPinVerification, *, workspace_id: str) -> None:
    if ver.event_kind in {"verified", "tofu_pinned", "pinning_disabled"}:
        return
    try:
        from openprogram.state.audit_chain import get_audit_chain_store

        get_audit_chain_store().append(
            category="mcp_supply_chain",
            action=ver.event_kind,
            outcome="blocked" if not ver.allowed else "observed",
            workspace_id=workspace_id,
            resource=f"{ver.server_name}:{ver.tool_name}",
            metadata={
                "status": ver.status,
                "pinned_sha256": ver.pinned_sha256,
                "observed_sha256": ver.observed_sha256,
                "changed_fields": list(ver.changed_fields),
                "injection_hits": list(ver.injection_hits),
                "reason": ver.reason,
            },
        )
    except Exception:
        _log.debug("failed appending MCP supply-chain audit entry", exc_info=True)
    if not ver.allowed and ver.event_kind in {"tool_poisoning", "rug_pull"}:
        try:
            from openprogram.state.safeguards.dlp import get_anomaly_detector

            get_anomaly_detector().record_event(
                f"mcp:{ver.server_name}",
                kind="mcp_supply_chain",
                dlp_hits=1,
            )
        except Exception:
            _log.debug("failed recording MCP supply-chain anomaly", exc_info=True)


def verify_remote_mcp_tool(
    server_name: str,
    tool: Any,
    *,
    workspace_id: str = "default",
    store: MCPSupplyChainStore | None = None,
) -> MCPPinVerification:
    """Scan and verify an MCP tool against its pinned SHA-256 manifest before registration."""
    if store is None and resolve_mcp_pin_policy(workspace_id).mode == "off":
        raw_name = tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", None)
        return MCPPinVerification(
            allowed=True,
            status="pinned",
            event_kind="pinning_disabled",
            server_name=str(server_name or "").strip(),
            tool_name=str(raw_name or "").strip(),
            observed_sha256="",
            pinned_sha256="",
            reason="MCP supply-chain pinning is off",
        )
    hits = scan_mcp_tool_metadata(tool)
    target_store = store or get_mcp_supply_chain_store()
    ver = target_store.verify_and_record(
        server_name,
        tool,
        injection_hits=hits,
        workspace_id=workspace_id,
    )
    _emit_supply_chain_audit(ver, workspace_id=workspace_id)
    return ver


__all__ = ["scan_mcp_tool_metadata", "verify_remote_mcp_tool"]
