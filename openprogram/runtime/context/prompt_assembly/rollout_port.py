"""Layer-clean protocol port bridging runtime prompt assembly to operations prompt canary rollouts."""
from __future__ import annotations

import contextvars
import re
import threading
from typing import Any, Mapping, Protocol


class PromptRolloutPort(Protocol):
    """Port implemented in operations (e.g. ``PromptRolloutManager``) and consumed by runtime."""

    def resolve_variant(
        self,
        prompt_name: str,
        *,
        workspace_id: str | None = None,
        sticky_key: str | None = None,
    ) -> dict[str, Any] | None: ...

    def record_outcome(
        self,
        prompt_name: str,
        version: int,
        *,
        ok: bool,
        latency_ms: float = 0.0,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None: ...


_PORT_LOCK = threading.RLock()
_PORT: PromptRolloutPort | None = None
_ACTIVE_TEMPLATE_VAR: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "active_rollout_template",
    default=None,
)
_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def render_rollout_template(
    template_body: str,
    variables: Mapping[str, Any] | None = None,
) -> str:
    """Safely substitute ``{{var}}`` placeholders without evaluating arbitrary Python format specs."""
    if not variables:
        return template_body
    mapping = {str(k): str(v) for k, v in variables.items()}
    return _TEMPLATE_VAR_RE.sub(
        lambda m: mapping.get(m.group(1), m.group(0)),
        template_body,
    )


def set_active_rollout_template(spec: dict[str, Any] | None) -> contextvars.Token[dict[str, Any] | None]:
    """Bind the active prompt rollout template metadata into the current turn's ContextVar."""
    return _ACTIVE_TEMPLATE_VAR.set(dict(spec) if isinstance(spec, dict) else None)


def get_active_rollout_template() -> dict[str, Any] | None:
    """Return the active prompt rollout template metadata bound to this execution context."""
    return _ACTIVE_TEMPLATE_VAR.get()


def reset_active_rollout_template(token: contextvars.Token[dict[str, Any] | None]) -> None:
    """Reset the active prompt rollout template ContextVar."""
    _ACTIVE_TEMPLATE_VAR.reset(token)


def register_prompt_rollout_port(port: PromptRolloutPort | None) -> None:
    """Install or clear the active prompt canary rollout port."""
    global _PORT
    with _PORT_LOCK:
        _PORT = port


def get_prompt_rollout_port() -> PromptRolloutPort | None:
    """Return the active prompt canary rollout port, or ``None``."""
    with _PORT_LOCK:
        return _PORT


def reset_prompt_rollout_port() -> None:
    """Clear the registered prompt canary rollout port (used in tests)."""
    register_prompt_rollout_port(None)


def resolve_active_prompt_variant(
    prompt_name: str,
    *,
    workspace_id: str | None = None,
    sticky_key: str | None = None,
) -> dict[str, Any] | None:
    """Safely resolve active rollout variant metadata without ever breaking turn assembly."""
    port = get_prompt_rollout_port()
    if port is None:
        return None
    try:
        res = port.resolve_variant(
            prompt_name,
            workspace_id=workspace_id,
            sticky_key=sticky_key,
        )
        return dict(res) if isinstance(res, dict) else None
    except Exception:
        return None


def record_prompt_rollout_outcome(
    prompt_name: str,
    version: int,
    *,
    ok: bool,
    latency_ms: float = 0.0,
    workspace_id: str | None = None,
) -> dict[str, Any] | None:
    """Record live turn execution metrics against an active prompt rollout version."""
    port = get_prompt_rollout_port()
    if port is None:
        return None
    try:
        return port.record_outcome(
            prompt_name,
            int(version),
            ok=bool(ok),
            latency_ms=float(latency_ms),
            workspace_id=workspace_id,
        )
    except Exception:
        return None


__all__ = [
    "PromptRolloutPort",
    "get_active_rollout_template",
    "get_prompt_rollout_port",
    "record_prompt_rollout_outcome",
    "register_prompt_rollout_port",
    "render_rollout_template",
    "reset_active_rollout_template",
    "reset_prompt_rollout_port",
    "resolve_active_prompt_variant",
    "set_active_rollout_template",
]
