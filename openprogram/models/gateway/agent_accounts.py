"""Which credential of a provider an outside agent is set to use.

After yetone/magpie ``internal/provider/agent_accounts.go`` and
``internal/gateway/agent_accounts.go`` (MIT License, Copyright (c) yetone).
An agent can be set to one account or key of a provider (magpie's nb5p:
Claude Code on one key of a relay, Codex on another, so the relay's
dashboard shows each one's use). The pick is the provider's
``agent_accounts`` in ``config.json``, ``{agent id: credential id}``.

The gateway holds each request of the agent to its picks while the
request runs (:func:`hold`, through ``models/auth/held_accounts.py``): a
provider set for the agent is served by that credential alone, and while it
rests or is off the request goes on to the model's fallbacks, never to the
provider's other keys; every other provider serves as before, and the
models the agent sees are its usual ones. A credential the provider no
longer has (a key taken out, an account signed out) holds nothing.

OpenProgram's own requests are held the same way as the agent
``openprogram`` (``held_accounts.OWN_AGENT``, magpie's ``OwnAgent``): its
chats and programs, memory, the gateway's own MCP servers' asks, and the
gateway's own web search while it answers an agent (:func:`own`, magpie
``ownHeld``: with none picked for it that stays the agent's).

Set with ``PUT /api/gateway/agent-accounts`` (``gateway_status.py``) and told
on ``GET …/openprogram/accounts`` as each account's ``agents``.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from openprogram.host._platform.language import Both
from openprogram.models.auth.held_accounts import OWN_AGENT, PICKS_KEY as KEY, credential_ref, picks


class AgentAccountError(ValueError):
    """A pick that can't be made: no such agent, provider or credential."""


def _providers() -> dict[str, dict[str, Any]]:
    from openprogram.models.providers.settings.config_read import read_providers_config
    return read_providers_config()


_ref = credential_ref


def agent_accounts(agent: str) -> dict[str, str]:
    """Every credential ``agent`` is set to use, ``{provider: credential id}``
    (magpie ``AgentAccounts``): one a provider no longer has is left out."""
    agent = (agent or "").strip().lower()
    if not agent:
        return {}
    out: dict[str, str] = {}
    for provider, cfg in _providers().items():
        raw = cfg.get(KEY) if isinstance(cfg, dict) else None
        if not isinstance(raw, dict):
            continue
        ref = next((str(v).strip() for k, v in raw.items() if str(k).strip().lower() == agent
                    and isinstance(v, str) and v.strip()), "")
        if not ref:
            continue
        found = _ref(provider, ref)
        if found:
            out[provider] = found
    return out


def agents_on(provider: str, credential: str) -> list[str]:
    """The agents set to use ``credential`` of ``provider``, for its account row."""
    return sorted(agent for agent, ref in picks(provider).items() if _ref(provider, ref) == credential)


def set_agent_account(provider: str, agent: str, ref: str) -> dict[str, str]:
    """Set the credential of ``provider`` that ``agent`` uses (magpie
    ``SetAgentAccount``): ``ref`` a credential's id, label or email; ``""``
    to let the agent use every one again. The provider's picks as kept."""
    agent = (agent or "").strip().lower()
    provider = (provider or "").strip()
    if not agent:
        raise AgentAccountError(Both("which agent?", "请指定 Agent"))
    if not provider:
        raise AgentAccountError(Both("which provider?", "请指定服务商"))
    ref = (ref or "").strip()
    if ref:
        found = _ref(provider, ref)
        if not found:
            raise AgentAccountError(Both(f"{provider} has no account or key {ref!r}", f"{provider} 没有账号或密钥 {ref!r}"))
        ref = found
    from openprogram.state.user.config import update_config

    def change(cfg: dict[str, Any]) -> None:
        providers = cfg.setdefault("providers", {})
        pcfg = providers.setdefault(provider, {})
        kept = {k: v for k, v in (pcfg.get(KEY) or {}).items() if str(k).strip().lower() != agent}
        if ref:
            kept[agent] = ref
        if kept:
            pcfg[KEY] = kept
        else:
            pcfg.pop(KEY, None)
    update_config(change)
    return picks(provider)


def hold_agent(agent: str) -> str:
    """The agent whose picks hold a request counted as ``agent`` (magpie
    ``holdAgent``): its own id, in lower case."""
    return (agent or "").strip().lower()


@contextmanager
def hold(agent: str, *, pin_provider: str = "", pin_credential: str = "") -> Iterator[None]:
    """Hold the requests made in this context, and the tasks started from it,
    to ``agent``'s picks (magpie ``agentHeld``). When ``pin_provider`` and
    ``pin_credential`` are supplied (e.g. a paired OpenProgram pinning a
    specific key on this computer), that credential takes precedence."""
    from openprogram.models.auth.held_accounts import holding
    who = hold_agent(agent)
    refs = agent_accounts(who) if who else {}
    if pin_provider and pin_credential:
        resolved = _ref(pin_provider, pin_credential)
        if resolved:
            refs = {**refs, pin_provider: resolved}
            if not who:
                who = "remote"
    with holding(who, refs):
        yield


def hold_request(agent: str) -> str:
    """Hold the rest of a gateway request as ``agent``'s (magpie
    ``agentHeld``, the gateway's middleware): its reply streamed, the tasks
    it starts, its advisor, compaction and native calls. ``agent`` back."""
    from openprogram.models.auth.held_accounts import hold_rest
    if agent:
        hold_rest(hold_agent(agent), agent_accounts(hold_agent(agent)))
    return agent


@contextmanager
def own() -> Iterator[None]:
    """OpenProgram's own ask made while it serves an agent (magpie
    ``ownHeld``): held as :data:`OWN_AGENT` when that is set to some
    credentials, else left the agent's as it is."""
    from openprogram.models.auth.held_accounts import holding
    refs = agent_accounts(OWN_AGENT)
    if not refs:
        yield
        return
    with holding(OWN_AGENT, refs):
        yield


__all__ = ["AgentAccountError", "KEY", "OWN_AGENT", "agent_accounts", "agents_on", "hold", "hold_agent",
           "hold_request", "own", "picks", "set_agent_account"]
