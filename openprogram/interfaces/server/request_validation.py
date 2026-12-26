"""Shared parameter validation helpers for HTTP routes and WebSocket actions.

Keeping request parsing and validation rules in one module prevents REST
endpoints and WebSocket handlers from drifting apart when fields or constraints
change.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from openprogram.host._platform.language import Both

TOKEN_CHANNEL_PLATFORMS = frozenset({"telegram", "discord", "slack"})
_CHANNEL_PATH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True, slots=True)
class AgentCreateSpec:
    """Validated parameters for creating an Agent via REST or WebSocket."""

    agent_id: str | None
    name: str
    provider: str
    model_id: str
    thinking_effort: str | None
    make_default: bool


def validate_set_setting_payload(
    raw: Any,
    *,
    allow_extra_keys: bool = False,
) -> tuple[str, Any]:
    """Validate a ``set_setting`` payload from REST or WebSocket.

    Returns ``(key, value)`` or raises ``ValueError`` with the exact reason
    expected by callers.
    """
    from openprogram.interfaces.server.routes.identity.credential_secrets import (
        is_declared_credential_name,
    )

    if not isinstance(raw, dict):
        raise ValueError("body must contain only key and value")
    if not allow_extra_keys and not set(raw).issubset({"key", "value"}):
        raise ValueError("body must contain only key and value")
    key = raw.get("key")
    if not isinstance(key, str) or not key:
        raise ValueError("Missing key")
    if is_declared_credential_name(key) or "api_key" in key.lower():
        raise ValueError("credentials are not settings")
    return key, raw.get("value")


def validate_agent_create_payload(
    raw: Any,
    *,
    default_thinking_effort: str | None = None,
    allow_blank_id: bool = False,
) -> AgentCreateSpec:
    """Validate an agent-creation payload from REST or WebSocket."""
    from openprogram.interfaces.server.routes.catalog.agents import (
        _short_text,
        _validated_patch,
    )

    if not isinstance(raw, dict):
        raise ValueError("request body must be an object")

    effort: str | None = None
    if "thinking_effort" in raw and raw["thinking_effort"] is not None:
        raw_effort = raw["thinking_effort"]
        if raw_effort == "" and default_thinking_effort is not None:
            raw_effort = default_thinking_effort
        effort = _validated_patch({"thinking_effort": raw_effort})["thinking_effort"]
    elif default_thinking_effort is not None:
        effort = _validated_patch({"thinking_effort": default_thinking_effort})[
            "thinking_effort"
        ]

    if "model" in raw and isinstance(raw["model"], dict):
        model_opts = _validated_patch({"model": raw["model"]})["model"]
        provider = model_opts["provider"]
        model_id = model_opts["id"]
    else:
        if (
            "model" in raw
            and raw["model"] is not None
            and not isinstance(raw["model"], str)
        ):
            raise ValueError("model must be an object")
        raw_provider = raw.get("provider")
        raw_model = raw.get("model")
        provider = _short_text(
            "" if raw_provider is None else raw_provider,
            "model.provider",
            limit=120,
        )
        model_id = _short_text(
            "" if raw_model is None else raw_model,
            "model.id",
            limit=200,
        )

    explicit_id = raw.get("id")
    use_explicit_id = explicit_id is not None and (
        not allow_blank_id or str(explicit_id).strip() != ""
    )
    if use_explicit_id:
        agent_id: str | None = _short_text(
            explicit_id, "id", required=True, limit=40
        )
        raw_name = raw.get("name")
        name = _short_text("" if raw_name is None else raw_name, "name", limit=80)
    else:
        agent_id = None
        name = _short_text(raw.get("name"), "name", required=True, limit=80)

    return AgentCreateSpec(
        agent_id=agent_id,
        name=name,
        provider=provider,
        model_id=model_id,
        thinking_effort=effort,
        make_default=bool(raw.get("default") or False),
    )


def validate_agent_delete(agent: Any) -> None:
    """Validate that an agent exists and is removable."""
    if agent is None:
        raise LookupError("agent not found")
    if getattr(agent, "default", False):
        raise PermissionError("the default agent cannot be deleted")


def validate_channel_account_payload(
    channel: Any,
    account_id: Any,
    token: Any,
) -> tuple[str, str, str]:
    """Validate and normalize token-based channel account registration inputs."""
    ch = channel.strip().lower() if isinstance(channel, str) else ""
    acct_id = account_id.strip() if isinstance(account_id, str) else ""
    tok = token.strip() if isinstance(token, str) else ""
    if ch not in TOKEN_CHANNEL_PLATFORMS:
        raise ValueError(Both(
            "Only token-based platforms (telegram/discord/slack) support direct "
            "account creation. For WeChat use the QR login via WebSocket action "
            "'start_channel_login' or the CLI.",
            "只有使用令牌的平台（telegram/discord/slack）可以直接创建账号。"
            "微信请使用 WebSocket 操作 'start_channel_login' 或命令行扫码登录。"))
    if not acct_id or not tok:
        raise ValueError(Both("channel, account_id, and token are required", "需要 channel、account_id 和 token"))
    if not _CHANNEL_PATH_ID.fullmatch(acct_id):
        raise ValueError(Both("invalid channel account id", "渠道账号的 ID 无效"))
    return ch, acct_id, tok


def validate_channel_account_credentials(
    channel: Any,
    account_id: Any,
    token: Any,
    app_token: Any = None,
) -> tuple[str, str, dict[str, str]]:
    """Validate channel account tokens and build credentials for storage."""
    ch, acct_id, bot_tok = validate_channel_account_payload(channel, account_id, token)
    creds: dict[str, str] = {"bot_token": bot_tok}
    if ch == "slack":
        app_tok = app_token.strip() if isinstance(app_token, str) else ""
        if not app_tok:
            raise ValueError(Both(
                "Slack requires both bot_token (xoxb-...) and app_token (xapp-...)",
                "Slack 需要 bot_token（xoxb-...）和 app_token（xapp-...）"))
        creds["app_token"] = app_tok
    return ch, acct_id, creds


def validate_channel_binding_payload(
    agent_id: Any,
    channel: Any,
    *,
    account_id: Any = None,
    peer: Any = None,
    peer_kind: Any = "direct",
) -> tuple[str, dict[str, Any]]:
    """Validate and build the routing match spec for ``bindings.add``."""
    clean_agent = agent_id.strip() if isinstance(agent_id, str) else ""
    clean_channel = channel.strip() if isinstance(channel, str) else ""
    if not clean_agent:
        raise ValueError(Both("agent_id is required", "需要 agent_id"))
    if not clean_channel:
        raise ValueError(Both("channel is required", "需要 channel"))

    match: dict[str, Any] = {"channel": clean_channel}
    if isinstance(account_id, str) and account_id.strip():
        match["account_id"] = account_id.strip()
    if peer is not None and peer != "":
        if isinstance(peer, dict):
            match["peer"] = peer
        else:
            peer_id = str(peer).strip()
            if peer_id:
                kind = (
                    peer_kind.strip()
                    if isinstance(peer_kind, str) and peer_kind.strip()
                    else "direct"
                )
                match["peer"] = {"kind": kind, "id": peer_id}
    return clean_agent, match
