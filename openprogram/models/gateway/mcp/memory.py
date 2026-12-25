"""OpenProgram Memory: the memory every agent shares, as an MCP server.

After yetone/magpie ``internal/gateway/memory_mcp.go`` (``memoryMCPCall``,
``memoryMCPTools``, ``memoryCallerOf``, ``memoryAgent``, ``rootDirs``,
``inProject``, ``memoryContext``, ``scopes``, ``memorySearch``,
``memorySave``, ``projectFilesNote``, ``memoryForget``,
``rememberMemoryClient``) and ``internal/gateway/hub_mcp.go``
(``hubRoots``, ``fileURI``) (MIT License, Copyright (c) yetone).

Served at ``/gateway/mcp/openprogram/memory`` (``mcp_serve.py``):
``memory_search``, ``memory_save``, ``memory_forget`` and
``memory_context``, so what one agent learns of the user another knows.
The memory is OpenProgram's own (``state/memory``, Scriptorium): the
personal workspace holds what is kept for everyone, a project's own
workspace (``project_layer``) what holds in one project, and
``topics/agents/<agent>.md`` in the personal one what is kept for one agent
alone. A search with scope ``all`` reads the project's, the personal one
and the caller's own, never another agent's.

Each memory is a record of a Topic file and is named by its place,
``[layer:]topics/<file>.md#^<id>``. A record cites the chat message it
rests on, so a save is first said in OpenProgram's session kept for the
agent's saves (``gateway-memory-<agent>``), as that agent's words on the
owner's behalf, and the record cites it. A memory forgotten is deleted
from its Topic; the workspace's history keeps it.

Who calls: the agent the hub's ``_meta`` names (``openprogram/client``), or
``X-OpenProgram-Mcp-Client``, or its gateway key or User-Agent, or the
client its session's ``initialize`` named. Which project: the roots the
hub's ``_meta`` names (``openprogram/roots``), else the folder
``X-OpenProgram-Cwd`` names, else the roots the agent answers
``roots/list`` with on the call's own stream, else the workspaces of a
Codex turn. A folder is a project when OpenProgram has the project
registered at it or above it. An agent on another computer has no folder
here, and OpenProgram's gateway keys can't be let use memory as magpie's
can (``access.Key.Memory``), so only an agent on this computer reads or
writes it.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, unquote, urlparse

from . import serve as mcp_serve

_log = logging.getLogger(__name__)

NAME = "memory"
SERVER_NAME = "openprogram-memory"
TITLE = "OpenProgram Memory"
#: The folder ``openprogram mcp memory`` was started in, and the client name
#: the agent gave at initialize (magpie ``MemoryCwdHeader``, ``MemoryClientHeader``).
CWD_HEADER = "X-OpenProgram-Cwd"
CLIENT_HEADER = "X-OpenProgram-Mcp-Client"
#: The ``_meta`` keys a call through the hub carries its caller in (magpie
#: ``HubRootsMeta``, ``HubClientMeta``).
ROOTS_META = "openprogram/roots"
CLIENT_META = "openprogram/client"

SEARCH_TOOL = "memory_search"
SAVE_TOOL = "memory_save"
FORGET_TOOL = "memory_forget"
CONTEXT_TOOL = "memory_context"
TOOLS = (SEARCH_TOOL, SAVE_TOOL, FORGET_TOOL, CONTEXT_TOOL)

GLOBAL = "global"
PROFILE, PREFERENCE, RULE = "profile", "preference", "rule"
REFERENCE, FACT, PROCEDURE, EPISODE = "reference", "fact", "procedure", "episode"
KINDS = (PROFILE, PREFERENCE, RULE, REFERENCE, FACT, PROCEDURE, EPISODE)
#: The Topic each kind of memory is kept in.
KIND_TOPICS = {PROFILE: "profile.md", PREFERENCE: "preferences.md", RULE: "rules.md",
               REFERENCE: "references.md", FACT: "facts.md", PROCEDURE: "procedures.md",
               EPISODE: "episodes.md"}
#: Where a memory kept for one agent alone is, by the agent's id.
AGENT_TOPICS = "topics/agents/"
#: The files under a project's root an agent reads the project's own
#: instructions from (magpie ``projectInstructionFiles``).
PROJECT_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".github/copilot-instructions.md", ".cursorrules")
#: How long the agent is given to say its roots (magpie ``hubRootsWait``).
ROOTS_WAIT = 3.0
#: The session the saves of an agent are said in, before its id.
SAVES_SESSION = "gateway-memory-"
#: How many sessions' clients are remembered, and for how long (magpie
#: ``memoryClientsKept``, ``memoryClientsFor``).
CLIENTS_KEPT = 1024
CLIENTS_FOR = 24 * 3600.0
#: Names that say nothing of which agent called (magpie ``memoryAgent``).
_NOT_AGENTS = {"", "openprogram", "mcp", "other", "go-http-client", "python-httpx", "python-requests",
               "curl", "node-fetch", "node", "undici", "axios", "aiohttp", "okhttp", "wget"}
_ID = re.compile(r"\s\^([A-Za-z0-9_-]+)\s*$")
_FOOTNOTE = re.compile(r"\[\^[^\]]+\]")
_KINDS_SAID = ", ".join(KINDS)


def tools() -> list[dict[str, Any]]:
    """The tools as ``tools/list`` gives them (magpie ``memoryMCPTools``)."""
    project_arg = {"type": "string", "description": "Another project than the one you work in: its folder on this "
                   "computer (absolute, or relative to yours), or its name or id as memory_context shows it"}
    return [
        {"name": SEARCH_TOOL, "title": "Search memory",
         "description": "Searches what is remembered from earlier conversations with the user, in any agent: their "
                        "preferences, rules, facts about them and their projects, how things are done. Search before "
                        "asking the user something they may have told you before, and when starting work in a "
                        "project. With no query, lists the memories.",
         "inputSchema": {"type": "object", "properties": {
             "query": {"type": "string", "description": "What to look for, in a few words"},
             "scope": {"type": "string", "enum": ["all", "project", "global"],
                       "description": "project: this project's memories; global: those for every project; "
                                      "all (default): both, and yours"},
             "kind": {"type": "string", "description": "Only memories of this kind: " + _KINDS_SAID},
             "project": project_arg,
             "tags": {"type": "array", "items": {"type": "string"},
                      "description": "Only memories with every one of these tags"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": SAVE_TOOL, "title": "Save memory",
         "description": "Remembers one thing for later conversations, in every agent: what the user asks you to "
                        "remember, a preference or rule they state, a correction they make, a fact about them or "
                        "the project that will still hold next time. One fact per memory, written so it reads on "
                        "its own. Don't save what is in the code or its history, a task's progress, or secrets. "
                        "Memory is for what holds for the user across projects. A rule, convention or fact of one "
                        "project belongs in that project's own instruction files or docs (AGENTS.md and the like) "
                        "when it keeps them: offer to write it there instead, and don't save what they already say "
                        "or what disagrees with them. Saving what is already remembered merges into it; with id, "
                        "changes that memory.",
         "inputSchema": {"type": "object", "properties": {
             "text": {"type": "string", "description": "The memory, one self-contained fact or instruction"},
             "kind": {"type": "string", "enum": list(KINDS),
                      "description": "profile: who the user is; preference: how they like things; rule: what must "
                                     "or must not be done; reference: where something is; fact: something true of "
                                     "a project; procedure: how something is done; episode: a decision or event "
                                     "worth recalling"},
             "scope": {"type": "string", "enum": ["project", "global", "agent"],
                       "description": "project: holds only in this project (default for facts, references, "
                                      "procedures and episodes); global: holds everywhere (default for profile, "
                                      "preference and rule); agent: only for you"},
             "tags": {"type": "array", "items": {"type": "string"},
                      "description": "A few words to find it by (a topic, a tool, a language)"},
             "why": {"type": "string", "description": "Why it holds, when the user said, so it can be judged later"},
             "id": {"type": "string", "description": "A memory's id, to change that memory rather than save a new one"},
             "project": project_arg},
             "required": ["text"]},
         "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True,
                         "openWorldHint": False}},
        {"name": FORGET_TOOL, "title": "Forget memory",
         "description": "Forgets a memory when the user says it is wrong or no longer holds: it is no longer searched "
                        "or given to agents, and memory's history keeps it for the user to look at.",
         "inputSchema": {"type": "object", "properties": {
             "id": {"type": "string", "description": "The memory's id, from memory_search"}}, "required": ["id"]},
         "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True,
                         "openWorldHint": False}},
        {"name": CONTEXT_TOOL, "title": "Memory context",
         "description": "Says who the memory server takes you for: the agent \"only for you\" is kept for, the project "
                        "\"this project\" means, how each was found, and where a search looks. Check it before saving "
                        "or moving memories for an agent or a project.",
         "inputSchema": {"type": "object", "properties": {
             "project": {"type": "string", "description": "A project to check instead of the one you work in, as "
                                                          "memory_search and memory_save take it"}}},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    ]


# Arguments as a model writes them (magpie flexTags, flexCount)

def flex_tags(value: Any) -> Optional[list[str]]:
    """Tags as a list, or one string of them split at commas; ``None`` for none given."""
    if value is None:
        return None
    if isinstance(value, list):
        return [str(t).strip() for t in value if str(t).strip()]
    if isinstance(value, str):
        return [t.strip() for t in re.split(r"[,，]", value) if t.strip()]
    return []


def flex_count(value: Any) -> int:
    """A count as a number or one in a string; 0 for anything else."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(max(min(value, 1e6), -1e6)) if value == value else 0
    if isinstance(value, str):
        try:
            return flex_count(float(value.strip()))
        except ValueError:
            return 0
    return 0


def flex_flag(value: Any) -> bool:
    """A yes or no as a model writes it: true, "true", 1 or "yes"."""
    return str(value).strip().strip('"').lower() in ("true", "1", "yes")


# Who calls

def agent_name(name: str) -> str:
    """``name`` when it names an agent: not OpenProgram itself nor an HTTP
    library, which says nothing of which agent; Codex's clients all as
    ``codex`` (magpie ``memoryAgent``)."""
    low = (name or "").strip().lower()
    if low.startswith("codex"):
        return "codex"
    product = low.split("/", 1)[0].split(" ", 1)[0]
    if low in _NOT_AGENTS or product in _NOT_AGENTS:
        return ""
    return (name or "").strip()


class _Clients:
    """The agents the clients of the server named at initialize, by
    ``Mcp-Session-Id`` (magpie ``sessionClients``)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by: dict[str, tuple[str, float]] = {}

    def set(self, session: str, agent: str) -> None:
        if not session or not agent:
            return
        now = time.time()
        with self._lock:
            if len(self._by) >= CLIENTS_KEPT:
                for key, (_, at) in list(self._by.items()):
                    if now - at > CLIENTS_FOR:
                        del self._by[key]
                while len(self._by) >= CLIENTS_KEPT:
                    del self._by[next(iter(self._by))]
            self._by[session] = (agent, now)

    def of(self, session: str) -> str:
        with self._lock:
            return self._by.get(session or "", ("", 0.0))[0]


clients = _Clients()


def remember_client(call: mcp_serve.Call) -> None:
    """Keeps the client name an initialize gave under its session (magpie
    ``rememberMemoryClient``)."""
    info = call.params.get("clientInfo") if isinstance(call.params, dict) else None
    name = info.get("name") if isinstance(info, dict) else ""
    clients.set(call.session, agent_name(str(name or "")))


def root_dirs(uris: list[str]) -> list[str]:
    """The folders of file URIs (magpie ``rootDirs``): ``file:///C:/p`` is ``C:\\p``."""
    out = []
    for uri in uris or []:
        try:
            parsed = urlparse(str(uri))
        except ValueError:
            continue
        if parsed.scheme != "file" or not parsed.path:
            continue
        path = unquote(parsed.path)
        if len(path) > 2 and path[0] == "/" and path[2] == ":":
            path = path[1:].replace("/", "\\")
        out.append(path)
    return out


def file_uri(folder: str) -> str:
    """The ``file://`` URI of ``folder`` (magpie ``fileURI``)."""
    path = str(folder).replace("\\", "/")
    if not path.startswith("/"):
        path = "/" + path
    return "file://" + quote(path)


async def roots_of(call: mcp_serve.Call, meta: dict[str, Any]) -> list[str]:
    """The agent's folders as file URIs (magpie ``hubRoots``): what it answers
    ``roots/list`` with on the call's own stream, else the workspaces of
    Codex's turn its ``_meta`` names. An agent on another computer has none."""
    if not call.local:
        return []
    roots: list[str] = []
    try:
        answer = await mcp_serve.ask_client(call, "roots/list", None, ROOTS_WAIT)
        for root in ((answer.get("result") or {}).get("roots") or []):
            uri = root.get("uri") if isinstance(root, dict) else None
            if isinstance(uri, str) and uri.startswith("file:"):
                roots.append(uri)
    except (mcp_serve.CantAsk, TimeoutError):
        pass
    if not roots:
        turn = meta.get("x-codex-turn-metadata") if isinstance(meta, dict) else None
        spaces = turn.get("workspaces") if isinstance(turn, dict) else None
        for folder in sorted(spaces or {}):
            if os.path.isabs(folder):
                roots.append(file_uri(folder))
    return roots


class Project:
    """A project OpenProgram has registered: its id, name, folder and the
    workspace its memory is kept in."""

    def __init__(self, ident: str, name: str, folder: str, root: Path) -> None:
        self.id, self.name, self.folder, self.root = ident, name, folder, root

    @property
    def scope(self) -> str:
        return "project:" + self.id


def _projects() -> list[Any]:
    try:
        from openprogram.state.store.project.project_store import list_projects
        return [p for p in list_projects() if not p.is_default]
    except Exception:  # noqa: BLE001 - an unreadable registry knows no project
        _log.debug("projects not read for memory", exc_info=True)
        return []


def _project(registered: Any) -> Optional[Project]:
    from openprogram.state.memory.management.config import load_memory_config
    from openprogram.state.memory.project_layer import project_memory_root
    if not load_memory_config().project_layer:
        return None
    return Project(registered.id, registered.name or registered.id, registered.path,
                   project_memory_root(registered.id))


def project_of(folder: str) -> Optional[Project]:
    """The project registered at ``folder`` or the nearest folder above it;
    ``None`` when there is none (nothing is registered here)."""
    try:
        here = Path(folder).expanduser().resolve()
    except (OSError, ValueError):
        return None
    best, depth = None, -1
    for registered in _projects():
        for root in [registered.path, *(registered.source_folders or [])]:
            if not root:
                continue
            try:
                top = Path(root).expanduser().resolve()
            except (OSError, ValueError):
                continue
            if (here == top or top in here.parents) and len(top.parts) > depth:
                best, depth = registered, len(top.parts)
    return _project(best) if best is not None else None


class Caller:
    """Who calls (magpie ``memoryCaller``): the agent, ``""`` when it can't be
    told, the project it works in and the folder it was found by, how each
    was found, and whether the call named the project itself."""

    def __init__(self) -> None:
        self.agent = ""
        self.agent_from = ""
        self.project: Optional[Project] = None
        self.folder = ""
        self.project_from = ""
        self.asked = False

    def scopes(self, which: str = "") -> list[str]:
        """The scopes a search looks in (magpie ``scopes``)."""
        which = (which or "").strip().lower()
        if which in ("", "all"):
            out = [GLOBAL]
            if self.project is not None:
                out.append(self.project.scope)
            if self.agent:
                out.append("agent:" + self.agent)
            return out
        if which == GLOBAL:
            if self.asked:
                raise mcp_serve.ToolFailed("a project goes with scope project or all, not global")
            return [GLOBAL]
        if which == "project":
            if self.project is None:
                raise mcp_serve.ToolFailed(_NO_PROJECT)
            return [self.project.scope]
        raise mcp_serve.ToolFailed(f"scope {which!r} isn't all, project or global")

    def where_said(self, scopes: list[str]) -> str:
        """Where a search looked, the last line of its answer."""
        parts = []
        for scope in scopes:
            if scope == GLOBAL:
                parts.append("everywhere")
            elif scope.startswith("project:") and self.project is not None:
                parts.append("project " + self.project.name)
            elif scope.startswith("agent:"):
                parts.append("agent " + scope[len("agent:"):])
        return "(looked in: " + ", ".join(parts) + ")"

    def in_project(self, arg: str) -> "Caller":
        """The caller in the project a call names (magpie ``inProject``): a
        folder on this computer, absolute or under the caller's own, or a
        project's id or name. ``""`` leaves it as it is."""
        arg = (arg or "").strip()
        if not arg:
            return self
        if os.path.isabs(arg):
            found = project_of(arg) if os.path.isdir(arg) else None
            if found is None:
                raise mcp_serve.ToolFailed(f"project {arg!r} isn't a project's folder on this computer")
            return self._with(found, arg, "the project argument (a folder)")
        key = arg[len("project:"):] if arg.startswith("project:") else arg
        known = _projects()
        named = [p for p in known if p.id == key] or [p for p in known if (p.name or "").lower() == key.lower()]
        if len(named) == 1:
            found = _project(named[0])
            if found is not None:
                return self._with(found, named[0].path, "the project argument (a name)")
        if self.folder:
            folder = os.path.join(self.folder, arg)
            found = project_of(folder) if os.path.isdir(folder) else None
            if found is not None:
                return self._with(found, folder, "the project argument (a folder)")
        if len(named) > 1:
            raise mcp_serve.ToolFailed(f"project {arg!r} names {len(named)} projects: give one's id "
                                       f"({', '.join(sorted(p.id for p in named))})")
        names = sorted(p.name or p.id for p in known)
        have = ", ".join(names[:10]) + (", …" if len(names) > 10 else "") if names else "none yet"
        raise mcp_serve.ToolFailed(f"project {arg!r} is neither a folder here nor a project OpenProgram knows "
                                   f"(it knows {have})")

    def _with(self, project: Project, folder: str, how: str) -> "Caller":
        out = Caller()
        out.__dict__.update(self.__dict__)
        out.project, out.folder, out.project_from, out.asked = project, folder, how, True
        return out


_NO_PROJECT = ("there is no project here: the folder you work in isn't a project OpenProgram knows. Use scope "
               "global, or work in a project folder")


async def caller_of(call: mcp_serve.Call, meta: dict[str, Any]) -> Caller:
    """Who ``call`` is from (magpie ``memoryCallerOf``)."""
    c = Caller()
    for name, how in ((meta.get(CLIENT_META), "the client the MCP hub names"),
                      (call.headers.get(CLIENT_HEADER), "the client named at openprogram mcp memory's initialize")):
        if not c.agent and isinstance(name, str) and agent_name(name):
            c.agent, c.agent_from = agent_name(name), how
    if not c.agent and agent_name(call.agent):
        c.agent, c.agent_from = agent_name(call.agent), "the request's key or User-Agent"
    if not c.agent:
        named = clients.of(call.session)
        if named:
            c.agent, c.agent_from = named, "the client named at this session's initialize"
    if not call.local:
        return c
    if isinstance(meta.get(ROOTS_META), list):
        dirs, how = root_dirs(meta[ROOTS_META]), "the roots the MCP hub names"
    elif (cwd := (call.headers.get(CWD_HEADER) or "").strip()):
        dirs, how = [cwd], "the folder the client runs in"
    else:
        dirs, how = root_dirs(await roots_of(call, meta)), "the agent's roots or its Codex turn"
    for folder in dirs:
        found = project_of(folder)
        if found is not None:
            c.project, c.folder, c.project_from = found, folder, how
            break
    return c


# The memory itself

def _enabled() -> None:
    from openprogram.state.memory import is_enabled
    if not is_enabled():
        raise mcp_serve.ToolFailed("OpenProgram's memory is off (Settings › Memory): nothing is read or kept")


def _layers(c: Caller, scopes: list[str]):
    """The workspaces the scopes read, the project's first."""
    from openprogram.state.memory import store
    from openprogram.state.memory.project_layer import has_notes
    from openprogram.state.memory.retrieval.layers import Layer, LayeredMemory
    layers = []
    if c.project is not None and c.project.scope in scopes and has_notes(c.project.root):
        layers.append(Layer("project", c.project.root))
    if GLOBAL in scopes or any(s.startswith("agent:") for s in scopes):
        layers.append(Layer("personal", store.ensure()))
    return LayeredMemory(layers) if layers else None


def _kept_for(path: str, scopes: list[str]) -> bool:
    """Whether a hit's file is one the scopes read: another agent's own
    memories are left out, and only the caller's own read under ``agent:``."""
    bare = path.split(":", 1)[1] if path.startswith(("project:", "personal:")) else path
    if not bare.startswith(AGENT_TOPICS):
        return GLOBAL in scopes or any(s.startswith("project:") for s in scopes)
    agent = bare[len(AGENT_TOPICS):].rsplit(".md", 1)[0]
    return "agent:" + agent in scopes


def _kind_of(path: str) -> str:
    bare = path.split(":", 1)[1] if ":" in path else path
    name = bare.rsplit("/", 1)[-1]
    for kind, topic in KIND_TOPICS.items():
        if name == topic:
            return kind
    return "memory"


def _scope_of(path: str, c: Caller) -> str:
    """Where a memory holds, as an agent reads it."""
    bare = path.split(":", 1)[1] if path.startswith(("project:", "personal:")) else path
    if bare.startswith(AGENT_TOPICS):
        return "only for you (" + bare[len(AGENT_TOPICS):].rsplit(".md", 1)[0] + ")"
    if path.startswith("project:") and c.project is not None:
        return "this project (" + c.project.name + ")"
    return "everywhere"


def _clean(text: str) -> str:
    """A record's text without its footnote marks and id."""
    text = _ID.sub("", text)
    return " ".join(_FOOTNOTE.sub("", text).split())


def _line(ident: str, path: str, text: str, c: Caller) -> str:
    """One memory as an agent reads it (magpie ``memoryLine``)."""
    return f"[{ident}] {_kind_of(path)}, {_scope_of(path, c)}: {_clean(text)}"


def search(c: Caller, args: dict[str, Any]) -> str:
    """``memory_search`` (magpie ``memorySearch``)."""
    from openprogram.state.memory.backend import sanitize_context
    from openprogram.state.memory.management.config import load_memory_config
    _enabled()
    scopes = c.scopes(str(args.get("scope") or ""))
    limit = min(max(flex_count(args.get("limit")), 0), 50) or 10
    kind = str(args.get("kind") or "").strip().lower()
    if kind and kind not in KINDS:
        raise mcp_serve.ToolFailed(f"kind {args.get('kind')!r} isn't one of {_KINDS_SAID}")
    tags = [t.lower() for t in flex_tags(args.get("tags")) or []]
    query = str(args.get("query") or "").strip()
    memory = _layers(c, scopes)
    hits: list[tuple[str, str, str]] = []
    if memory is not None:
        method = load_memory_config().retrieval_method
        if query and method != "agent":
            found = memory.search(query, top_k=limit * 3, method=method).get("results") or []
            for hit in found:
                block = str(hit.get("memory_id") or hit.get("event_id") or "").split(":", 1)[0]
                if block:
                    hits.append((f"{hit.get('path')}#^{block}", str(hit.get("path") or ""),
                                 str(hit.get("content") or "")))
        else:
            # every record line ends in its id, " ^<id>"; a literal query
            # narrows it to the lines saying the words
            for match in memory.grep(" ^", prefix="topics/").get("matches") or []:
                text = str(match.get("text") or "")
                ident = _ID.search(text)
                if ident and (not query or query.lower() in text.lower()):
                    hits.append((f"{match.get('path')}#^{ident.group(1)}", str(match.get("path") or ""), text))
    once: dict[str, tuple[str, str, str]] = {}
    for hit in hits:  # one line for a memory: its best claim
        once.setdefault(hit[0], hit)
    hits = list(once.values())
    hits = [h for h in hits if _kept_for(h[1], scopes)
            and (not kind or _kind_of(h[1]) == kind)
            and all(f"#{t}" in h[2].lower() for t in tags)][:limit]
    if not hits:
        if not query:
            return "Nothing is remembered here yet. " + c.where_said(scopes)
        return f"Nothing remembered matches {json.dumps(query, ensure_ascii=False)}. " + c.where_said(scopes)
    lines = [sanitize_context(_line(ident, path, text, c)) for ident, path, text in hits]
    return "\n".join(lines + [c.where_said(scopes)])


def _said(c: Caller, text: str) -> str:
    """Says the save in the agent's saves session and is the citation of it."""
    from openprogram.state.authority import stamp_schema
    from openprogram.state.memory import chat_references
    from openprogram.state.store.current import current_store
    agent = c.agent or "agent"
    session = SAVES_SESSION + re.sub(r"[^A-Za-z0-9_.-]", "-", agent)
    store = current_store()
    try:
        if store.get_session(session) is None and hasattr(store, "create_session"):
            store.create_session(session, "main", title=f"{agent}: saved to memory", source="gateway")
    except Exception:  # noqa: BLE001 - the message is appended either way
        _log.debug("memory saves session %s not created", session, exc_info=True)
    message_id = "m-" + secrets.token_hex(8)
    message = stamp_schema({
        "id": message_id, "role": "user", "timestamp": time.time(), "source": "gateway_mcp",
        "content": f"{agent} saves to memory: {text}",
        # an agent on the owner's computer, given the gateway by the owner
        "speaker_kind": "agent", "speaker_id": f"gateway/{agent}", "speaker_display": agent,
        "principal_id": "owner/local", "authority_tier": "owner", "interaction": "non-interactive",
    })
    if hasattr(store, "append_after_head"):
        # After the agent's earlier saves: only a session's first message needs no predecessor.
        store.append_after_head(session, message)
    else:
        store.say(session, message_id, message["content"], **{k: v for k, v in message.items()
                                                               if k not in ("id", "role", "content")})
    return chat_references.ref(session, message_id)


def _workspace(root: Path, project: bool):
    from openprogram.state.memory import store
    from openprogram.state.memory.management import MemoryWorkspace
    from openprogram.state.memory.management.config import load_memory_config
    from openprogram.state.memory.project_layer import use

    class _Open:
        def __enter__(self):
            self._use = use(root, write=True) if project else nullcontext()
            self._use.__enter__()
            if project:
                store.ensure()
            self._space = closing(MemoryWorkspace(root, config=load_memory_config()))
            return self._space.__enter__()

        def __exit__(self, *exc):
            try:
                self._space.__exit__(*exc)
            finally:
                self._use.__exit__(*exc)
    return _Open()


def _place(ident: str, c: Caller) -> tuple[Path, bool, str]:
    """The workspace, whether it is a project's, and the record id of a
    memory's id (``[layer:]topics/<file>.md#^<id>``, or the record id alone)."""
    from openprogram.state.memory import store
    path, sep, block = ident.strip().rpartition("#^")
    if not sep:
        path, block = "", ident.strip().lstrip("^")
    if not block:
        raise mcp_serve.ToolFailed("a memory's id is as memory_search gives it, [layer:]topics/<file>.md#^<id>")
    if path.startswith("project:"):
        if c.project is None:
            raise mcp_serve.ToolFailed(f"{ident} is a project's memory, and no project is known here: name the "
                                       "project (project)")
        return c.project.root, True, block
    return store.ensure(), False, block


def save(c: Caller, args: dict[str, Any]) -> str:
    """``memory_save`` (magpie ``memorySave``)."""
    from openprogram.state.memory.management.transaction import TransactionError
    _enabled()
    text = " ".join(str(args.get("text") or "").split())
    ident = str(args.get("id") or "").strip()
    if not text:
        raise mcp_serve.ToolFailed("memory_save needs the text to remember")
    kind = str(args.get("kind") or "").strip().lower()
    if kind and kind not in KINDS:
        raise mcp_serve.ToolFailed(f"kind {args.get('kind')!r} isn't one of {_KINDS_SAID}")
    which = str(args.get("scope") or "").strip().lower()
    if c.asked:
        which = which or "project"
        if which != "project":
            raise mcp_serve.ToolFailed("a project goes with scope project, not " + which)
    if not which and not ident:
        which = GLOBAL
        if c.project is not None and kind not in ("", PROFILE, PREFERENCE, RULE):
            which = "project"
    kind = kind or FACT
    body = text
    tags = flex_tags(args.get("tags")) or []
    if tags:
        body += " " + " ".join("#" + re.sub(r"\s+", "-", t) for t in tags)
    why = " ".join(str(args.get("why") or "").split())
    if why:
        body += f" (why: {why})"
    try:
        if ident:
            root, in_project, block = _place(ident, c)
            source = _said(c, text)
            with _workspace(root, in_project) as space:
                space.update(memory_changes=[{"op": "update_record", "memory_id": block, "content": body,
                                              "time": None, "sources": [{"source": source, "label": "agent save"}]}],
                             commit_message=f"memory: {c.agent or 'an agent'} changed a memory",
                             current_ref=source)
            return f"Changed: [{ident}] {body}"
        if which == "agent":
            if not c.agent:
                raise mcp_serve.ToolFailed("the memory server can't tell which agent you are, so it can't keep a "
                                           "memory for you alone: use scope global or project")
            from openprogram.state.memory import store
            root, in_project = store.ensure(), False
            topic = AGENT_TOPICS + re.sub(r"[^A-Za-z0-9_.-]", "-", c.agent) + ".md"
            headings = [kind.capitalize()]
        elif which == "project":
            if c.project is None:
                raise mcp_serve.ToolFailed(_NO_PROJECT)
            root, in_project, topic, headings = c.project.root, True, "topics/" + KIND_TOPICS[kind], []
        elif which == GLOBAL:
            from openprogram.state.memory import store
            root, in_project, topic, headings = store.ensure(), False, "topics/" + KIND_TOPICS[kind], []
        else:
            raise mcp_serve.ToolFailed(f"scope {args.get('scope')!r} isn't project, global or agent")
        same = _already(root, text)
        if same:
            return "Already remembered: " + same
        source = _said(c, text)
        with _workspace(root, in_project) as space:
            result = space.update(
                memory_changes=[{"op": "create_record", "content": body, "time": None,
                                 "destination": {"topic_path": topic, "headings": headings, "position": "end"},
                                 "sources": [{"source": source, "label": "agent save"}]}],
                commit_message=f"memory: {c.agent or 'an agent'} saved a memory", current_ref=source)
    except TransactionError as exc:
        raise mcp_serve.ToolFailed(exc.message) from None
    blocks = [b for b in (result.block_ids or {}).values() if isinstance(b, str)] or list(result.block_ids or {})
    named = (("project:" if in_project else "") + topic + "#^" + blocks[-1]) if blocks else topic
    path = ("project:" if in_project else "") + topic
    return "Remembered: " + _line(named, path, body, c) + _project_files_note(c, path, kind)


#: At most this many records go into one change of the workspace.
RECORDS_AT_ONCE = 40
#: A link of another app's notes: to a file beside them, or ``[[name]]``.
_OTHER_LINK = re.compile(r"\[\[([^\]]+)\]\]|\[([^\]]+)\]\((?!https?://)[^)]*\)")


def save_records(c: Caller, texts: list[str], kind: str) -> list[str]:
    """Keeps records another app has already written, at most ``RECORDS_AT_ONCE``,
    as one change: in the memory of ``c``'s project, else the personal one.
    Returns their ids, by which :func:`forget` takes them back."""
    _enabled()
    lines = []
    for text in texts:
        text = _OTHER_LINK.sub(lambda link: link.group(1) or link.group(2), text)
        line = _clean(text).lstrip("# ")
        if line:
            lines.append(line)
    if not lines:
        return []
    from openprogram.state.memory import store
    root = c.project.root if c.project is not None else store.ensure()
    source = _said(c, "\n\n".join(lines))
    destination = {"topic_path": "topics/" + KIND_TOPICS[kind], "headings": [], "position": "end"}
    with _workspace(root, c.project is not None) as space:
        space.update(
            memory_changes=[{"op": "create_record", "content": line, "time": None, "destination": destination,
                             "sources": [{"source": source, "label": "import"}]} for line in lines],
            commit_message=f"memory: {len(lines)} records of {c.agent} imported", current_ref=source)
    # By the message they cite, which no other record does: a text alone can be that of an older record.
    from openprogram.state.memory.markdown.parser import read_topic_tree
    layer = "project:" if c.project is not None else ""
    return [f"{layer}topics/{unit.topic_path.removeprefix('topics/')}#^{unit.memory_id}"
            for unit in read_topic_tree(root / "topics").units if source in unit.source_refs]


def _already(root: Path, text: str) -> str:
    """The line of a record already saying ``text``, ``""`` when none does."""
    from openprogram.state.memory.retrieval import inspect
    try:
        found = inspect.grep(root, text[:200], prefix="topics/", limit=5)
    except Exception:  # noqa: BLE001 - nothing found is nothing merged
        return ""
    for match in found.get("matches") or []:
        line = str(match.get("text") or "")
        ident = _ID.search(line)
        if ident and _clean(line).lower().startswith(text.lower()):
            return f"[{match.get('path')}#^{ident.group(1)}] {_clean(line)}"
    return ""


def _project_files_note(c: Caller, path: str, kind: str) -> str:
    """Points a save that belongs in the project's own instruction files
    there (magpie ``projectFilesNote``): a memory of the caller's project,
    or a rule or procedure kept for everyone, saved in a project that keeps
    such files."""
    if c.project is None:
        return ""
    in_project = path.startswith("project:")
    if not (in_project and kind not in (PROFILE, PREFERENCE)
            or not in_project and not path.startswith(AGENT_TOPICS) and kind in (RULE, PROCEDURE)):
        return ""
    found = [f for f in PROJECT_FILES if (Path(c.project.folder) / f).is_file()]
    if not found:
        return ""
    files = ", ".join(found)
    if in_project:
        return ("\nThis project keeps its own instructions in " + files + ". A rule or fact of the project is "
                "better written there, where everyone working on it reads it and it is kept up to date with the "
                "project: offer the user to add it there, and forget this memory once it is.")
    return ("\nIf this holds only in this project, it belongs in the project's own " + files + " rather than in "
            "memory: offer the user to add it there, and forget this memory once it is.")


def forget(c: Caller, args: dict[str, Any]) -> str:
    """``memory_forget`` (magpie ``memoryForget``)."""
    from openprogram.state.memory.management.transaction import TransactionError
    _enabled()
    ident = str(args.get("id") or "").strip()
    if not ident:
        raise mcp_serve.ToolFailed("memory_forget needs the memory's id, from memory_search")
    root, in_project, block = _place(ident, c)
    try:
        with _workspace(root, in_project) as space:
            space.update(memory_changes=[{"op": "delete_record", "memory_id": block}],
                         commit_message=f"memory: {c.agent or 'an agent'} forgot a memory")
    except TransactionError as exc:
        raise mcp_serve.ToolFailed(exc.message) from None
    return f"Forgotten: [{ident}]"


def context(c: Caller) -> tuple[str, dict[str, Any]]:
    """Who the server takes the caller for and where its searches look, as
    text and as an object (magpie ``memoryContext``)."""
    scopes = c.scopes("")
    ctx: dict[str, Any] = {"server": {"name": SERVER_NAME, "version": mcp_serve.server_version()},
                           "scopes": scopes, "agent": None, "project": None}
    lines = []
    if c.agent:
        ctx["agent"] = {"id": c.agent, "from": c.agent_from}
        lines.append(f"Agent: {c.agent} (from {c.agent_from}); scope agent keeps memories for it alone.")
    else:
        lines.append("Agent: unknown. Nothing named the client: an MCP client names itself at initialize "
                     "(clientInfo.name) on this session; until then scope agent can't be used.")
    if c.project is not None:
        ctx["project"] = {"key": c.project.id, "name": c.project.name, "scope": c.project.scope,
                          "from": c.project_from, **({"folder": c.folder} if c.folder else {})}
        lines.append(f"Project: {c.project.name} ({c.project.id}), from {c.project_from}"
                     + (f", folder {c.folder}" if c.folder else "") + "; scope project keeps memories there.")
    else:
        lines.append("Project: none. None of your folders is a project OpenProgram knows: give memory_search and "
                     "memory_save a project (a folder, or a name), or work in a project folder.")
    lines.append("A search with scope all looks in: " + ", ".join(scopes) + ".")
    lines.append(f"{SERVER_NAME} {mcp_serve.server_version()}")
    return "\n".join(lines), ctx


INSTRUCTIONS = ("Memory shared by every agent the user works with. Search it when starting a task, and before asking "
                "the user something they may have said before; save what they ask to be remembered, and "
                "preferences, rules and corrections they state; forget what they say no longer holds.")


async def handle(call: mcp_serve.Call) -> mcp_serve.Result:
    """One request (magpie ``memoryMCPCall``)."""
    if call.method == "initialize":
        remember_client(call)
        return mcp_serve.initialize(call, SERVER_NAME, TITLE, INSTRUCTIONS), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": tools()}, None
    if call.method != "tools/call":
        return mcp_serve.not_found(call.method)
    if not call.local:
        # what is known of this computer's user: only its own agents
        return mcp_serve.tool_result("OpenProgram's memory answers the agents on this computer alone", True), None
    name, args = call.tool, call.arguments
    if name not in TOOLS:
        return mcp_serve.invalid(f"unknown tool {name}: this server has {', '.join(TOOLS[:-1])} and {TOOLS[-1]}")
    meta = call.params.get("_meta") if isinstance(call.params.get("_meta"), dict) else {}
    c = await caller_of(call, meta)
    if name != FORGET_TOOL:
        c = c.in_project(str(args.get("project") or ""))
    if name == SEARCH_TOOL:
        return mcp_serve.tool_result(search(c, args)), None
    if name == SAVE_TOOL:
        return mcp_serve.tool_result(save(c, args)), None
    if name == FORGET_TOOL:
        return mcp_serve.tool_result(forget(c, args)), None
    said, ctx = context(c)
    return {**mcp_serve.tool_result(said), "structuredContent": ctx}, None


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's memory", handle))

__all__ = ["CLIENT_HEADER", "CWD_HEADER", "NAME", "SERVER", "TOOLS", "Caller", "caller_of", "context", "forget",
           "handle", "project_of", "root_dirs", "save", "search", "tools"]
