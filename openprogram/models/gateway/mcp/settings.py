"""OpenProgram Settings: how OpenProgram is set up, as an MCP server.

After yetone/magpie ``internal/gateway/settings_mcp.go`` (``settingsMCP``,
``settingsMCPCall``, ``settingsToolNames``) and
``internal/settingsmcp/settingsmcp.go`` (``Tools``, ``Call``, ``config``,
``models``, ``settingRows``, ``setSetting``, ``typed``, ``setAgentModel``,
``secretWord``, ``effortField``, ``modelField``, ``shownField``,
``settable``, ``Hidden``, ``Writable``) (MIT License, Copyright (c) yetone).

Served at ``/gateway/mcp/openprogram/settings`` (``mcp_serve.py``): it reads
how OpenProgram is set up (the outside agents and the models each is on,
the providers without a key or token, the enabled models, the settings)
and changes what the Agents page's model pickers and the model settings
change, through the same saves (``agents.engine.connect``,
``state.settings.set_setting``). A change is made only when the user asks
for it, and says what it changed.

What it never does: read or write a key, token or sign-in; add, remove,
sign in or out of a provider; connect an agent to the gateway or take it
out. A setting that can hold a secret shows ``(hidden)``. Only an agent on
this computer, which could change these itself, is answered.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from openprogram.host._platform.language import speaking

from . import serve as mcp_serve
from .memory import flex_count

_log = logging.getLogger(__name__)

NAME = "settings"
SERVER_NAME = "openprogram-settings"
TITLE = "OpenProgram Settings"
GET_CONFIG = "get_config"
LIST_MODELS = "list_models"
LIST_SETTINGS = "list_settings"
SET_SETTING = "set_setting"
SET_AGENT_MODEL = "set_agent_model"
TOOLS = (GET_CONFIG, LIST_MODELS, LIST_SETTINGS, SET_SETTING, SET_AGENT_MODEL)
HIDDEN_VALUE = "(hidden)"
#: Settings whose values are never read here, beside every secret one: an
#: OpenTelemetry endpoint or its headers may carry a token (magpie ``Hidden``).
HIDDEN_PREFIXES = ("telemetry.otel.",)
#: The settings set_setting changes, each with what it is: the model and
#: routing choices the gateway and the agents read on each request (magpie
#: ``Writable``). Every other setting is read only here.
WRITABLE = {
    "search.default_provider": "the search a model that can't search the web is searched for with",
    "model_fallback.mode": "whether a request that fails on its model is sent on to the fallback models",
    "model_fallback.models": "the models a failed request is sent on to, in order",
    "auto_model.exclude": "the enabled models Auto does not choose",
    "models.prompt_cache_ttl": "how long a provider keeps a prompt's cache",
    "context.auto_compact_percent": "how full a context window is before it is compacted",
    "context.auto_compact_token_limit": "the tokens at which a conversation is compacted at the latest, 0 for no limit",
    "harnesses.context_cap": "the largest context window the gateway tells an outside agent of, 0 for none",
}
_SECRET_WORDS = ("key", "secret", "token", "login", "account", "password", "cookie", "auth")


def tools() -> list[dict[str, Any]]:
    """The tools as ``tools/list`` gives them (magpie ``tools.Tools``)."""
    read = {"readOnlyHint": True, "openWorldHint": False}
    write = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    return [
        {"name": GET_CONFIG, "title": "How OpenProgram is set up",
         "description": "The agents on this computer and the models each is on, and the providers, each with whether "
                        "it is set up. No key, token or sign-in is in it.",
         "inputSchema": {"type": "object", "properties": {}}, "annotations": read},
        {"name": LIST_MODELS, "title": "Models",
         "description": "The models agents can be put on: each one's id (what set_agent_model and the model settings "
                        "take), name, effort levels, context window and whether it takes images.",
         "inputSchema": {"type": "object", "properties": {
             "query": {"type": "string", "description": "Only models whose id or name has these words"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100,
                       "description": "How many to give at most"}}},
         "annotations": read},
        {"name": LIST_SETTINGS, "title": "Settings",
         "description": "Every setting: its key, type, value now, default, choices, and whether set_setting can "
                        "change it. A setting that can hold a secret shows (hidden).",
         "inputSchema": {"type": "object", "properties": {
             "query": {"type": "string", "description": "Only settings whose key has these letters"}}},
         "annotations": read},
        {"name": SET_SETTING, "title": "Change a setting",
         "description": "Sets one of the model settings list_settings marks writable, checked and saved as the "
                        "Settings page saves it. Only when the user asks for the change. value is the setting's "
                        "JSON (a string, number, true/false or list); null puts it back to its default.",
         "inputSchema": {"type": "object", "properties": {
             "key": {"type": "string", "description": "The setting's key, as list_settings gives it"},
             "value": {"description": "The value, or null for the default"}}, "required": ["key", "value"]},
         "annotations": write},
        {"name": SET_AGENT_MODEL, "title": "Put an agent on a model",
         "description": "Sets a model or effort field of an agent that is connected to OpenProgram, as the Agents "
                        "page's picker does: a model field to one of the models list_models gives, an effort field "
                        "to one of its levels. Only when the user asks for the change. The agent may need a restart "
                        "to read it; the answer says so.",
         "inputSchema": {"type": "object", "properties": {
             "agent": {"type": "string", "description": "The agent's id, as get_config gives it"},
             "field": {"type": "string", "description": "The field's key, as get_config gives it (model when not "
                                                        "given)"},
             "value": {"type": "string", "description": "A model id from list_models, or an effort level"}},
             "required": ["agent", "value"]},
         "annotations": write},
    ]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1, default=str)


# Agents' fields (magpie secretWord, effortField, modelField, shownField, settable)

def secret_word(key: str) -> bool:
    low = (key or "").lower()
    return any(word in low for word in _SECRET_WORDS)


def effort_field(field: Any) -> bool:
    low = field.key.lower()
    return low == "effort" or low.endswith("_effort") or low.endswith(" effort")


def model_field(field: Any) -> bool:
    low = field.key.lower()
    return low == "model" or "model" in low or low in ("small", "subagent", "planner", "advisor")


def shown_field(field: Any) -> bool:
    return not secret_word(field.key) and (model_field(field) or effort_field(field))


def settable(field: Any) -> bool:
    """set_agent_model changes the field: a model of the catalog, or a level
    of an effort field. The user's own settings of the agent (``kept``) and a
    choice of several are not."""
    if not shown_field(field) or field.kept or field.multi:
        return False
    return effort_field(field) and field.options is not None or model_field(field) and field.options is None \
        or model_field(field) and field.with_catalog


def _status(agent_id: str) -> dict[str, Any]:
    from ..agents import engine
    try:
        with speaking("en"):  # for a model
            return engine.status(agent_id)
    except Exception:  # noqa: BLE001 - an agent that can't be read shows unset
        _log.debug("status of %s not read", agent_id, exc_info=True)
        return {}


def config() -> dict[str, Any]:
    """``get_config`` (magpie ``config``)."""
    from .. import agents
    out: dict[str, Any] = {"agents": [], "providers": []}
    for agent in agents.detected():
        status = _status(agent.id)
        wired = bool((status.get("config") or {}).get("applied"))
        values = status.get("values") or {}
        row: dict[str, Any] = {"id": agent.id, "name": agent.name, "connected": wired}
        fields = []
        for field in agent.fields:
            if not shown_field(field) or field.quiet and not values.get(field.key):
                continue
            fields.append({"key": field.key, "label": field.label, "value": str(values.get(field.key) or ""),
                           "settable": wired and settable(field)})
        if fields:
            row["fields"] = fields
        out["agents"].append(row)
    try:
        from openprogram.state.facts import model as model_facts
        for name, state in sorted(model_facts.provider_status().items()):
            out["providers"].append({"id": name, "method": str(state.get("method") or ""),
                                     "set_up": bool(state.get("available"))})
    except Exception as exc:  # noqa: BLE001 - said, not failed
        out["unread"] = str(exc)
    return out


def _models() -> list[dict[str, Any]]:
    from ..conversion import enabled_model_refs
    return enabled_model_refs()


def models(query: str = "", limit: int = 0) -> dict[str, Any]:
    """``list_models`` (magpie ``models``)."""
    limit = min(limit if limit > 0 else 100, 500)
    words = (query or "").lower().split()
    out: dict[str, Any] = {"models": []}
    more = 0
    for row in _models():
        hay = f"{row.get('id')} {row.get('name') or ''}".lower()
        if any(word not in hay for word in words):
            continue
        if len(out["models"]) == limit:
            more += 1
            continue
        entry: dict[str, Any] = {"id": row["id"], "name": row.get("name") or row["id"]}
        if row.get("thinking_levels"):
            entry["efforts"] = list(row["thinking_levels"])
        if row.get("context_window"):
            entry["context"] = row["context_window"]
        if row.get("vision"):
            entry["images"] = True
        out["models"].append(entry)
    if more:
        out["more"] = more
    return out


def _hidden(spec: Any) -> bool:
    return bool(spec.secret) or spec.key.startswith(HIDDEN_PREFIXES)


def setting_rows(query: str = "") -> list[dict[str, Any]]:
    """``list_settings`` (magpie ``settingRows``)."""
    from openprogram.state import settings
    q = (query or "").strip().lower()
    rows = []
    for spec in settings.SETTINGS:
        if q and q not in spec.key.lower():
            continue
        row: dict[str, Any] = {"key": spec.key, "type": _type_word(spec.widget), "writable": spec.key in WRITABLE}
        if _hidden(spec):
            row["value"] = HIDDEN_VALUE
        else:
            row["value"] = settings.setting_value(spec.key)
            row["default"] = settings.setting_default(spec.key)
        if spec.choices is not None:
            try:
                row["choices"] = list(spec.choices())
            except Exception:  # noqa: BLE001 - a choice that can't be listed offers none
                row["choices"] = []
        if spec.key in WRITABLE:
            row["what"] = WRITABLE[spec.key]
        elif spec.label:
            row["what"] = spec.label
        rows.append(row)
    return rows


def _type_word(widget: str) -> str:
    return {"toggle": "boolean", "number": "number", "enum": "string", "text": "string"}.get(widget, "JSON")


def set_setting(key: str, value: Any) -> str:
    """``set_setting`` (magpie ``setSetting``): saved as the Settings page
    saves it (``state.settings.set_setting``); a value that doesn't check
    out writes nothing."""
    from openprogram.state import settings
    spec = next((s for s in settings.SETTINGS if s.key == key), None)
    if key not in WRITABLE:
        if spec is not None:
            raise mcp_serve.ToolFailed(f"{key} is changed in OpenProgram's Settings, not here: nothing was changed")
        raise mcp_serve.ToolFailed(f"no setting {key!r} (list_settings names them): nothing was changed")
    was = settings.setting_value(key)
    if value is None and spec.default_from is not None:
        # Written down, today's default would stop following the setting it depends on.
        settings.forget_setting(key)
        return _json({"key": key, "was": was, "now": settings.setting_value(key)})
    if value is None:
        value = spec.default
    elif isinstance(value, str) and spec.widget == "toggle":
        value = {"on": True, "true": True, "yes": True, "off": False, "false": False, "no": False}.get(
            value.strip().lower(), value)
    elif isinstance(value, str) and spec.widget == "json" and not value.strip().startswith(("[", "{")):
        value = [v.strip() for v in value.split(",") if v.strip()]
    if spec.widget == "json" and not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    result = settings.set_setting(key, value)
    if result.get("error"):
        raise mcp_serve.ToolFailed(f"{result['error']}: nothing was changed")
    return _json({"key": key, "was": was, "now": settings.setting_value(key)})


def set_agent_model(agent_id: str, key: str, value: str) -> str:
    """``set_agent_model`` (magpie ``setAgentModel``): as the Agents page's
    picker sets it (``engine.connect`` with the field changed), held to what
    keeps the agent on OpenProgram: a model of its catalog, or one of the
    field's levels. An agent not connected isn't connected here, and nothing
    is put back to the agent's own default."""
    from .. import agents
    from ..agents import engine
    if not agent_id:
        raise mcp_serve.ToolFailed("say which agent (get_config gives their ids): nothing was changed")
    agent = agents.find(agent_id)
    if agent is None:
        raise mcp_serve.ToolFailed(f"no agent {agent_id!r} (get_config gives their ids): nothing was changed")
    key = key or "model"
    field = agent.field(key)
    if field is None or not settable(field):
        keys = [f.key for f in agent.fields if settable(f)]
        if not keys:
            raise mcp_serve.ToolFailed(f"{agent.name} has no field that is set here: nothing was changed")
        raise mcp_serve.ToolFailed(f"{agent.name}'s {key!r} isn't set here (these are: {', '.join(keys)}): "
                                   "nothing was changed")
    status = _status(agent.id)
    if not (status.get("config") or {}).get("applied"):
        raise mcp_serve.ToolFailed(f"{agent.name} isn't connected to OpenProgram: it is connected on OpenProgram's "
                                   "Agents page, and nothing was changed")
    if not value or value.lower() == "default":
        raise mcp_serve.ToolFailed(f"a value is needed: putting {agent.name}'s {field.label} back to its own default "
                                   "is done on OpenProgram's Agents page, and nothing was changed")
    if effort_field(field):
        levels = [str(o[0]) for o in (field.options() if field.options else []) if o and o[0]]
        if value not in levels:
            raise mcp_serve.ToolFailed(f"{value!r} isn't one of {agent.name}'s {field.label} levels "
                                       f"({', '.join(levels)}): nothing was changed")
    else:
        value = engine.strip_ref(value)
        if value.startswith("openprogram/"):
            value = value[len("openprogram/"):]
        ids = {row["id"] for row in _models()}
        own = {str(o[0]) for o in (field.options() if field.with_catalog and field.options else []) if o}
        if value not in ids and value not in own:
            raise mcp_serve.ToolFailed(f"{value!r} isn't one of OpenProgram's models offered to {agent.name} "
                                       "(list_models gives them): nothing was changed")
    values = dict(status.get("values") or {})
    before = str(values.get(field.key) or "")
    values[field.key] = value
    try:
        # an agent's call, not the user's own pick: an app they took off the gateway stays off
        with speaking("en"):  # for a model
            after = engine.connect(agent.id, values, options={"automatic": True})
    except Exception as exc:  # noqa: BLE001 - said as the picker says it
        raise mcp_serve.ToolFailed(f"{exc}: nothing was changed") from None
    out: dict[str, Any] = {"agent": agent.id, "field": field.key, "was": before,
                           "now": str((after.get("values") or {}).get(field.key) or value)}
    notice = " ".join(filter(None, (after.get("notice"), after.get("startNotice"))))
    if notice:
        out["notice"] = notice
    if after.get("restart"):
        out["restart"] = f"{agent.name} reads it once it is restarted"
    return _json(out)


def call_tool(name: str, args: dict[str, Any]) -> str:
    """Runs one tool (magpie ``tools.Call``)."""
    if name == GET_CONFIG:
        return _json(config())
    if name == LIST_MODELS:
        return _json(models(str(args.get("query") or ""), flex_count(args.get("limit"))))
    if name == LIST_SETTINGS:
        return _json(setting_rows(str(args.get("query") or "")))
    if name == SET_SETTING:
        if "value" not in args:
            raise mcp_serve.ToolFailed("value is needed (null puts the setting back to its default): nothing was "
                                       "changed")
        return set_setting(str(args.get("key") or "").strip(), args.get("value"))
    if name == SET_AGENT_MODEL:
        return set_agent_model(str(args.get("agent") or "").strip(), str(args.get("field") or "").strip(),
                               str(args.get("value") or "").strip())
    raise mcp_serve.ToolFailed(f"no tool {name!r}")


INSTRUCTIONS = ("How OpenProgram is set up on this computer: the agents and the models each is on, the providers and "
                "their models, and the settings. Read it before suggesting a change. A change is made only when the "
                "user asks for it, and says what it changed. Keys, tokens and sign-ins are never read or written "
                "here, and nothing is removed.")


def handle(call: mcp_serve.Call) -> mcp_serve.Result:
    """One request (magpie ``settingsMCPCall``)."""
    if call.method == "initialize":
        return mcp_serve.initialize(call, SERVER_NAME, TITLE, INSTRUCTIONS), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": tools()}, None
    if call.method != "tools/call":
        return mcp_serve.not_found(call.method)
    if call.tool not in TOOLS:
        return mcp_serve.invalid(f"unknown tool {call.tool}")
    if not call.local:
        # how this computer's OpenProgram is set up, and a change to it
        return mcp_serve.tool_result("OpenProgram's settings MCP server answers the agents on this computer alone",
                                     True), None
    return mcp_serve.tool_result(call_tool(call.tool, call.arguments)), None


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's settings", handle))

__all__ = ["NAME", "SERVER", "TOOLS", "WRITABLE", "config", "handle", "models", "set_agent_model", "set_setting",
           "setting_rows", "settable", "tools"]
