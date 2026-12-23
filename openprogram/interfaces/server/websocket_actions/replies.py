"""Correlation metadata for direct websocket replies."""

from openprogram.interfaces.server.ws_errors import safe_operation_metadata


def request_reference(cmd: dict, action: str) -> dict[str, str]:
    """Preserve the payload of anonymous requests. Never tag broadcasts."""
    identifier = safe_operation_metadata(cmd.get("request_id"))
    return {"request_id": identifier, "action": action} if identifier is not None else {}
