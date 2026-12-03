"""Which agent a gateway request came from, for the usage ledger.

After yetone/magpie ``internal/gateway/agentpath.go``, ``gateway.go``
``agentOf`` and ``usage.AgentOf`` (MIT License, Copyright (c) yetone), in
this order:

1. the path: an agent that can be given neither a key of its own nor a
   User-Agent is given ``/gateway/agent/<id>/…`` as its address; the prefix
   is taken off (:func:`take_agent_path`) and the rest is served as it is.
   A path an agent asks for at its endpoint host's root, where its address
   can't reach (``Agent.root_paths``), is first moved under its own
   (:func:`root_path`);
2. the key: one made by ``keys.token_for`` names its agent;
3. Claude Science by its surface header; any ``cursor…`` User-Agent as
   Cursor Private Inference's; a Codex turn an app started under its own
   name (``codexForHost``) as Codex's;
4. the User-Agent, matched against the registry's prefixes;
5. else the protocol the request speaks.

A Claude Code clone (after magpie ``claude_clones.go``) is an agent that
sends Claude Code's own headers, so it reads as Claude Code everywhere:
omp, whose pi-ai OAuth shaping sends ``claude-cli/…``. Its system prompt is
its own, so a Messages request named by its User-Agent alone whose system
block begins with a clone's words is that clone's (:func:`with_clone`),
and so are the side calls of a session it was known in (a title, a commit
message), whose prompts say nothing of it. Only what the caller is named
changes; what goes upstream is what came.
"""
from __future__ import annotations

import functools
import threading
from collections import OrderedDict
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
        # ``/gateway/agent/<id>.<mac>/…``: the agent's own key in its address
        # (``Agent.path_keyed``), which lets it in whatever bearer it sends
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


def path_agent(scope: dict[str, Any]) -> Optional[str]:
    """The agent a request's own path named (:func:`take_agent_path`) by its
    id, not by a key in it; ``None`` for none (magpie ``pathAgent``)."""
    state = scope.get("state") or {}
    if state.get(PATH_KEY_STATE):
        return None
    return state.get(_STATE_KEY) or None


def root_path(scope: dict[str, Any]) -> Optional[str]:
    """Rewrite a path an agent asks for at its endpoint host's root (an
    agent's ``root_paths``: Muse Code's ``/muse-code/models``, magpie
    ``museModels``) to that agent's own path; the agent, else ``None``."""
    path = str(scope.get("path") or "")
    agent_id = root_paths().get(path) if path and not path.startswith("/gateway/") else None
    if agent_id:
        scope["path"] = f"{AGENT_PATH}{agent_id}{path}"
        scope["raw_path"] = scope["path"].encode("latin-1")
    return agent_id


@functools.lru_cache(maxsize=1)
def root_paths() -> dict[str, str]:
    """Each agent's root path and its id, read once: every page the server
    serves outside ``/api/`` and ``/gateway/`` is checked against it."""
    from .agents import all_agents
    return {path: agent.id for agent in all_agents() for path in agent.root_paths}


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
    from .science import SCIENCE_ID, is_science
    if is_science(request.headers) and find(SCIENCE_ID, agents) is not None:
        # Claude Science's client sends an Anthropic SDK's User-Agent,
        # nothing of the app's own: its surface header says it
        return SCIENCE_ID
    user_agent = request.headers.get("user-agent") or ""
    if user_agent.strip().lower().startswith("cursor") and find(CURSOR_LOCAL, agents) is not None:
        # cursor-agent talks to Cursor's backend alone, never to a gateway:
        # a Cursor User-Agent here is Cursor Private Inference's
        # ("Cursor-CLI/…") sent with a key other than its own, one typed in
        # its Open configuration or a model's settings, and it is shown its
        # models as with its key
        return CURSOR_LOCAL
    if codex_for_host(request.headers) and find("codex", agents) is not None:
        return "codex"
    by_ua = agent_of_ua(user_agent, agents)
    return by_ua or protocol


#: The agent a Cursor User-Agent names here (Cursor Private Inference).
CURSOR_LOCAL = "cursor_local"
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


#: Each Claude Code clone and the words, lower-cased, a system block of its
#: own begins with; Claude Code's own prompt has none of them (magpie
#: ``claudeClones``).
CLAUDE_CLONES = (
    ("omp", ("you are omp's trusted coding assistant.",  # omp 19 (pi-coding-agent 19.1.1)
             "rfc 2119 keywords: must, required, should, recommended, may, optional.")),  # omp 18
)
#: The header Claude Code names its session in.
SESSION_HEADER = "x-claude-code-session-id"
#: How many sessions a clone is remembered in (magpie ``cloneSessionsMax``).
CLONE_SESSIONS_MAX = 4096
_clone_sessions: "OrderedDict[str, str]" = OrderedDict()
_clone_lock = threading.Lock()


def clone_by_prompt(body: Any) -> str:
    """The clone whose own words begin one of ``body``'s system blocks, ``""``
    when none's do (magpie ``cloneByPrompt``)."""
    system = body.get("system") if isinstance(body, dict) else None
    if isinstance(system, str):
        texts = [system]
    elif isinstance(system, list):
        texts = [str(block.get("text") or "") for block in system if isinstance(block, dict)]
    else:
        return ""
    for text in texts:
        start = text.strip().lower()
        for agent, lines in CLAUDE_CLONES:
            if any(start.startswith(line) for line in lines):
                return agent
    return ""


def with_clone(request: Any, body: Any) -> Optional[str]:
    """Name a Messages request the Claude Code clone its body shows it to be,
    or its session was known as (magpie ``withClone``, ``cloneOf``): kept in
    the request's state, so :func:`agent_of` answers it. ``None``, and the
    request named as before, for one with Claude Code's User-Agent named by
    its address, a key or Claude Science's header, or none of a clone's."""
    headers = request.headers
    if not str(headers.get("user-agent") or "").startswith("claude-cli/"):
        return None
    state = request.scope.setdefault("state", {})
    if state.get(_STATE_KEY):
        return None
    from .agents import all_agents, find
    from .keys import agent_of_key
    from .science import is_science
    if is_science(headers) or any(agent_of_key(key) for key in _presented_keys(headers)):
        return None
    agents = all_agents()
    session = str(headers.get(SESSION_HEADER) or "")[:128]
    agent = clone_by_prompt(body)
    if agent and find(agent, agents) is not None:
        if session:
            with _clone_lock:
                _clone_sessions[session] = agent
                _clone_sessions.move_to_end(session)
                while len(_clone_sessions) > CLONE_SESSIONS_MAX:
                    _clone_sessions.popitem(last=False)
    elif session:
        with _clone_lock:
            agent = _clone_sessions.get(session, "")
    else:
        agent = ""
    if not agent:
        return None
    state[_STATE_KEY] = agent
    return agent
