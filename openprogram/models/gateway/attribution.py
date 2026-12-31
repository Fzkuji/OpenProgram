"""Which agent a gateway request came from, for the usage ledger.

After yetone/magpie ``internal/gateway/agentpath.go``, ``gateway.go``
``agentOf`` and ``usage.AgentOf`` (MIT License, Copyright (c) yetone), in
this order:

1. the path: an agent that can be given neither a key of its own nor a
   User-Agent is given ``/gateway/agent/<id>/…`` as its address; the prefix
   is taken off (:func:`take_agent_path`) and the rest is served as it is;
2. the key: one made by ``keys.token_for`` names its agent;
3. a Codex turn an app started under its own name (``codexForHost``) as
   Codex's;
4. the User-Agent, matched against the registry's prefixes;
5. else the protocol the request speaks.
"""
from __future__ import annotations

from typing import Any, Optional

AGENT_PATH = "/gateway/agent/"
_STATE_KEY = "gateway_agent"
#: The scope state naming the agent whose own key its path carried.
PATH_KEY_STATE = "gateway_path_key"


def take_agent_path(scope: dict[str, Any]) -> Optional[str]:
    """Rewrite ``/gateway/agent/<id>/rest`` to ``/gateway/rest`` and keep the
    agent in the scope's state; a path naming no known agent is left as it is."""
    path = str(scope.get("path") or "")
    if not path.startswith(AGENT_PATH):
        return None
    agent_id, _, rest = path[len(AGENT_PATH):].partition("/")
    from .agents import find
    from .keys import agent_of_path_key
    keyed = agent_of_path_key(agent_id)
    if keyed:
        # ``/gateway/agent/<id>.<mac>/…``: the agent's own key in its address,
        # which lets it in whatever bearer it sends
        scope.setdefault("state", {})[PATH_KEY_STATE] = keyed
        segment, agent_id = agent_id, keyed
    else:
        segment = agent_id
    agent = find(agent_id) if agent_id else None
    if agent is None or agent.id != agent_id and agent_id not in agent.aliases:
        return None
    scope["path"] = "/gateway/" + rest
    raw = scope.get("raw_path")
    if isinstance(raw, (bytes, bytearray)):
        prefix = (AGENT_PATH + segment).encode("latin-1")
        scope["raw_path"] = b"/gateway" + bytes(raw)[len(prefix):] if bytes(raw).startswith(prefix) else scope["path"].encode("latin-1")
    scope.setdefault("state", {})[_STATE_KEY] = agent.id
    return agent.id


def _presented_keys(headers: Any, query: Any = None) -> list[str]:
    keys = []
    authorization = headers.get("authorization") or ""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() == "bearer" and token:
        keys.append(token.strip())
    for name in ("x-api-key", "x-goog-api-key"):
        if headers.get(name):
            keys.append(headers[name].strip())
    if query is not None and query.get("key"):
        keys.append(query["key"])
    return keys


def agent_of(request: Any, protocol: str) -> str:
    """The usage label of a request: its agent's id, else the protocol."""
    state = getattr(request, "scope", {}).get("state") or {}
    if state.get(_STATE_KEY):
        return state[_STATE_KEY]
    from .agents import all_agents, agent_of_ua, find
    from .keys import agent_of_key
    agents = all_agents()
    for key in _presented_keys(request.headers, getattr(request, "query_params", None)):
        named = agent_of_key(key)
        if named:
            agent = find(named, agents)
            return agent.id if agent else named
    user_agent = request.headers.get("user-agent") or ""
    if codex_for_host(request.headers) and find("codex", agents) is not None:
        return "codex"
    by_ua = agent_of_ua(user_agent, agents)
    return by_ua or protocol


#: The names, lower-cased, an app that runs Codex under its own name gives
#: Codex's turns (magpie ``codexHosts``).
CODEX_HOSTS = ("claude code", "t3 code", "t3code")


def codex_for_host(headers: Any) -> bool:
    """A Codex turn an app that runs several agents started under the app's
    own name (magpie ``codexForHost``): ``codex app-server`` takes its host's
    clientInfo name for its originator and User-Agent, so OpenAI's Codex
    plugin for Claude Code sends "Claude Code/…" and T3 Code "T3 Code";
    the headers Codex puts on every Responses turn (``x-codex-window-id``,
    ``x-codex-turn-metadata``) say it is Codex's. Only these hosts' names
    are taken back this way: an app that runs Codex as its one engine and
    names it after itself is counted as that app."""
    if not (headers.get("x-codex-window-id") or headers.get("x-codex-turn-metadata")):
        return False
    for value in (headers.get("user-agent") or "", headers.get("originator") or ""):
        if value.strip().lower().startswith(CODEX_HOSTS):
            return True
    return False
