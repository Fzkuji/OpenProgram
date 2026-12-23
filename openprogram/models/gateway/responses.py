"""OpenAI Responses (``POST /v1/responses``) in and out, for Codex.

A request that names a ``previous_response_id`` is given the conversation
that response ended (``prev_response.py``: kept per key for six hours,
unless the request says ``store: false``, as Codex does, sending its whole
input). ``service_tier: "priority"`` (Codex's Fast) asks the model's fast
mode (:func:`service_tier`). Codex's
freeform ``custom`` tools (``apply_patch``) reach the model as a function
with one string argument, ``input``, and come back as ``custom_tool_call``.
Reasoning comes back as a ``reasoning`` item whose ``encrypted_content``
carries the model's own signature, wrapped (``conversion.wrap_signature``).

Codex's hosted tools, after yetone/magpie ``internal/gateway/responses.go``
and ``toolsearch.go`` (MIT License, Copyright (c) yetone):

* A ``namespace`` tool (Codex's MCP servers, a ChatGPT sign-in's apps) is
  offered flat, each tool as ``<namespace>__<name>`` (:func:`flat_name`), as
  few models know namespaces; a call goes back to Codex by its name and
  namespace, with ``encrypted_function_args: []`` so Codex reads its
  arguments as plain.
* ``tool_search`` with ``execution: "client"`` (Codex names its MCP tools
  only in the search's description and hands over those searched for) is
  offered as the function it is; its call goes back as the
  ``tool_search_call`` Codex runs, and the tools a ``tool_search_output``
  found are offered from then on, after those Codex sent.
* A ``web_search*`` tool is searched for by the model's provider when it
  searches by itself (``conversion.searches``), else by OpenProgram's own
  search (:mod:`.web_search`); each search reaches Codex as a
  ``web_search_call`` item.
* ``spawn_agent`` names every enabled model, not only the five Codex lists
  (magpie ``codex_spawn_models.go``), and the "encrypted" marks Codex puts on
  some parameters are taken off (magpie ``unsealed``): nothing the gateway
  serves seals arguments.

A ``compaction`` item in the input (Codex's remote compaction, ``compact.py``)
goes back only to the provider that sealed it, carried as it came; for any
other model the request is refused, saying which model it was, rather than
the item dropped (magpie ``native_compaction.go``).

``text.format`` of type ``json_schema`` (the Codex app's titles, summaries
and commit messages, magpie ``codex_titles.go``) is asked natively of a
model on the Responses API and in the prompt of any other, whose reply is
then cut down to the one JSON value.

A model named bare (``codex-auto-review``, ``gpt-6-luna``: Codex's side
calls on its own models) that OpenProgram doesn't have follows the model
the conversation's own turns last went on (magpie ``codex_follow.go``).
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    Model,
    ServerToolUse,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

from . import conversion as cv
from . import web_search
from .conversion import GatewayError

#: Codex's tool search (magpie ``toolSearch``).
TOOL_SEARCH = "tool_search"
#: The most models :func:`_spawn_models` adds to spawn_agent (magpie ``spawnMost``).
SPAWN_MOST = 200
SPAWN_MORE = "More models that may be set as `model`:"
#: The id prefix OpenAI takes for each kind of call item (magpie ``openaiItemPrefix``).
ITEM_PREFIX = {"tool_search_call": "tsc_", "custom_tool_call": "ctc_", "function_call": "fc_"}
COMPACTION_KINDS = ("compaction", "compaction_summary")

_CODES = {
    "context_length": "context_length_exceeded",
    "rate_limit": "rate_limit_exceeded",
    "invalid_request": "invalid_request",
    "not_found": "model_not_found",
    "authentication": "invalid_api_key",
    "permission": "permission_denied",
    "overloaded": "server_is_overloaded",
    "api_error": "server_error",
}
_TYPES = {
    "context_length": "invalid_request_error",
    "invalid_request": "invalid_request_error",
    "not_found": "invalid_request_error",
    "authentication": "authentication_error",
    "permission": "permission_error",
    "rate_limit": "rate_limit_error",
}


def error_body(error: GatewayError) -> dict[str, Any]:
    """OpenAI's error object (Responses and Chat Completions share it)."""
    return {"error": {"message": error.message, "type": _TYPES.get(error.kind, "server_error"),
                      "param": getattr(error, "param", None),
                      "code": getattr(error, "code", None) or _CODES.get(error.kind, "server_error")}}


@dataclass(frozen=True)
class NamedTool:
    """How a tool offered under one name goes back to Codex: a custom tool's
    call as ``custom_tool_call``, a namespaced tool's by its own name and
    namespace, the tool search's as ``tool_search_call`` (magpie ``nsTool``)."""

    name: str = ""
    namespace: str = ""
    custom: bool = False
    search: bool = False


@dataclass
class ResponsesRequest:
    model: Model
    context: Context
    options: SimpleStreamOptions
    stream: bool
    named: dict[str, NamedTool] = field(default_factory=dict)
    #: The request offers a web_search tool.
    web_search: bool = False
    #: The reply is cut down to one JSON value (``text.format`` asked in the prompt).
    shape_json: bool = False

    @property
    def custom_tools(self) -> set[str]:
        return {name for name, tool in self.named.items() if tool.custom}

    def searched_here(self) -> bool:
        """The gateway answers the model's searches with OpenProgram's own."""
        return self.web_search and web_search._searcher is not None and not cv.searches(self.model)


def flat_name(namespace: str, name: str) -> str:
    """A namespaced tool's name as a model is offered it, ``namespace__name``,
    cut to 64 characters with a hash when longer (magpie ``provider.FlatName``)."""
    flat = f"{namespace}__{name}"
    if len(flat) <= 64:
        return flat
    digest = hashlib.sha256(f"{namespace}\x00{name}".encode("utf-8")).hexdigest()[:8]
    return f"{flat[:55]}_{digest}"


def unsealed(schema: Any) -> Any:
    """A tool's parameters without the ``"encrypted"`` marks Codex puts on
    some (spawn_agent's message): an upstream that honours them would seal
    the argument (magpie ``unsealed``)."""
    if isinstance(schema, dict):
        return {k: unsealed(v) for k, v in schema.items() if not (k == "encrypted" and isinstance(v, bool))}
    if isinstance(schema, list):
        return [unsealed(v) for v in schema]
    return schema


def search_found(tools: list[Any]) -> str:
    """What a model reads of a tool search's result: the tools it may call
    now, by the names it is offered them under (magpie ``searchFound``)."""
    names = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and tool.get("name"):
            names.append(tool["name"])
        elif tool.get("type") == "namespace":
            names += [flat_name(str(tool.get("name") or ""), nt["name"]) for nt in tool.get("tools") or []
                      if isinstance(nt, dict) and nt.get("type") == "function" and nt.get("name")]
    if not names:
        return "No tools matched the search."
    return "These tools are now available to call: " + ", ".join(names)


# Request

def _content_parts(value: Any) -> list[Any]:
    if isinstance(value, str):
        return [TextContent(text=value)] if value else []
    parts: list[Any] = []
    for part in value or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in {"input_text", "output_text", "text"} and part.get("text"):
            parts.append(TextContent(text=part["text"]))
        elif kind == "input_image":
            url = part.get("image_url")
            url = url.get("url") if isinstance(url, dict) else url
            image = cv.image_from_data_url(url or "")
            if image is not None:
                parts.append(image)
        elif kind == "input_file":
            parts.append(TextContent(text=f"[{part.get('filename') or 'file'} not passed to this model]"))
    return parts


def _compaction(model: Model, item: dict[str, Any]) -> ThinkingContent:
    """A compaction item carried back to the provider that sealed it, as it
    came (in a thinking block's signature, which the Responses API's request
    builder sends as the item it holds); refused for any other model."""
    from .compact import sealer_of
    sealed = item.get("encrypted_content")
    if not isinstance(sealed, str) or not sealed:
        raise GatewayError(400, "invalid_request", "a compaction item without encrypted_content can't be read")
    sealer = sealer_of(sealed)
    here = cv.model_ref(model)
    if model.api != "openai-responses":
        raise GatewayError(400, "invalid_request",
                           f"this conversation was compacted by {sealer or 'OpenAI'}, and only it can read the "
                           f"compaction; {here} can't. Continue it on {sealer or 'that model'}, or start a new one")
    if sealer and sealer != here and sealer.split("/", 1)[0] != model.provider:
        raise GatewayError(400, "invalid_request",
                           f"this conversation was compacted by {sealer}, and only it can read the compaction; "
                           f"continue it on {sealer}, or start a new one")
    kept = {k: v for k, v in item.items() if k != "id"}
    return ThinkingContent(thinking="", thinking_signature=json.dumps(kept, ensure_ascii=False))


def _input(model: Model, raw: Any, system: list[str], custom: set[str]) -> list[Any]:
    if isinstance(raw, str):
        return [UserMessage(content=raw, timestamp=cv.now_ms())]
    if not isinstance(raw, list):
        raise GatewayError(400, "invalid_request", "input must be a string or a list")
    out: list[Any] = []
    pending: list[Any] = []
    names: dict[str, str] = {}

    def flush() -> None:
        if pending:
            out.append(cv.assistant_message(model, list(pending)))
            pending.clear()

    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = item.get("type") or ("message" if "role" in item else None)
        if kind == "message":
            role = item.get("role")
            parts = _content_parts(item.get("content"))
            if role in {"system", "developer"}:
                system.extend(p.text for p in parts if isinstance(p, TextContent))
            elif role == "assistant":
                pending.extend(p for p in parts if isinstance(p, TextContent))
            elif parts:
                flush()
                out.append(UserMessage(content=parts, timestamp=cv.now_ms()))
        elif kind == "reasoning":
            summary = "\n\n".join(s.get("text", "") for s in item.get("summary") or [] if isinstance(s, dict))
            thinking = cv.thinking_for(model, summary, item.get("encrypted_content"), raw_is_anthropic=False)
            if thinking is not None:
                pending.append(thinking)
        elif kind in COMPACTION_KINDS:
            pending.append(_compaction(model, item))
        elif kind == "tool_search_call":
            call_id = cv.restore_tool_call_id(model, str(item.get("call_id") or item.get("id") or cv.new_id("call_")))
            names[call_id] = TOOL_SEARCH
            pending.append(ToolCall(id=call_id, name=TOOL_SEARCH, arguments=cv.json_arguments(item.get("arguments"))))
        elif kind == "tool_search_output":
            flush()
            call_id = cv.restore_tool_call_id(model, str(item.get("call_id") or ""))
            out.append(ToolResultMessage(tool_call_id=call_id, tool_name=TOOL_SEARCH,
                                         content=[TextContent(text=search_found(item.get("tools") or []))],
                                         timestamp=cv.now_ms()))
        elif kind in {"function_call", "custom_tool_call"}:
            call_id = cv.restore_tool_call_id(model, str(item.get("call_id") or item.get("id") or cv.new_id("call_")))
            name = str(item.get("name") or "")
            if item.get("namespace"):
                name = flat_name(str(item["namespace"]), name)
            names[call_id] = name
            if kind == "custom_tool_call":
                arguments = {"input": item.get("input") or ""}
            else:
                arguments = cv.json_arguments(item.get("arguments"))
            pending.append(ToolCall(id=call_id, name=name, arguments=arguments))
        elif kind in {"function_call_output", "custom_tool_call_output"}:
            flush()
            call_id = cv.restore_tool_call_id(model, str(item.get("call_id") or ""))
            output = item.get("output")
            if isinstance(output, dict):  # {"content": ..., "success": ...} from some clients
                output = output.get("content") or json.dumps(output, ensure_ascii=False)
            out.append(ToolResultMessage(tool_call_id=call_id, tool_name=names.get(call_id, ""),
                                         content=_content_parts(output) or [TextContent(text="")],
                                         timestamp=cv.now_ms()))
    flush()
    return out


def _custom_parameters(tool: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    description = str(tool.get("description") or "")
    fmt = tool.get("format") if isinstance(tool.get("format"), dict) else {}
    if fmt.get("type") == "grammar" and fmt.get("definition"):
        description += (f"\n\nPass the whole input as the `input` string. It follows this "
                        f"{fmt.get('syntax') or 'grammar'}:\n{fmt['definition']}")
    return description, {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"],
                         "additionalProperties": False}


def _spawn_models(description: str) -> str:
    """spawn_agent's description naming every enabled model a subagent may be
    put on, not only the five Codex lists (magpie ``spawnAgentModels``)."""
    if "Available model overrides" not in description or SPAWN_MORE in description:
        return description
    try:
        rows = cv.enabled_model_refs()
    except Exception:  # noqa: BLE001 - no catalog: the description as Codex wrote it
        return description
    more = [f"- `{row['id']}`: {row.get('name') or row['id']}" for row in rows if row["id"] not in description]
    if not more:
        return description
    return description.rstrip() + "\n" + SPAWN_MORE + "\n" + "\n".join(more[:SPAWN_MOST])


def _tools(raw: Any, named: dict[str, NamedTool], found: list[Any] = ()) -> tuple[list[Tool] | None, bool]:
    """The tools a model is offered, those Codex's searches found after those
    it sent, and whether a web search is among them."""
    tools: list[Tool] = []
    searching = False
    sent = list(raw or [])

    def offer(tool: Tool, how: NamedTool | None, searched: bool) -> None:
        if searched and any(t.name == tool.name for t in tools):
            return  # a tool searched for twice, or sent as well, is offered once
        if how is not None:
            named[tool.name] = how
        tools.append(tool)

    for at, tool in enumerate([*sent, *found]):
        if not isinstance(tool, dict):
            continue
        kind = str(tool.get("type") or "")
        searched = at >= len(sent)
        if kind.startswith("web_search"):
            searching = True
        elif kind == "function" and tool.get("name"):
            description = str(tool.get("description") or "")
            if tool["name"] == "spawn_agent":
                description = _spawn_models(description)
            offer(Tool(name=tool["name"], description=description,
                       parameters=unsealed(tool.get("parameters") or {"type": "object", "properties": {}})),
                  None, searched)
        elif kind == "custom" and tool.get("name"):
            description, parameters = _custom_parameters(tool)
            offer(Tool(name=tool["name"], description=description, parameters=parameters),
                  NamedTool(name=tool["name"], custom=True), searched)
        elif kind == "namespace" and tool.get("name"):
            space = str(tool["name"])
            for inner in tool.get("tools") or []:
                if not isinstance(inner, dict) or not inner.get("name"):
                    continue
                flat = flat_name(space, str(inner["name"]))
                if inner.get("type") == "function":
                    offer(Tool(name=flat, description=str(inner.get("description") or ""),
                               parameters=unsealed(inner.get("parameters") or {"type": "object", "properties": {}})),
                          NamedTool(name=str(inner["name"]), namespace=space), searched)
                elif inner.get("type") == "custom":
                    description, parameters = _custom_parameters(inner)
                    offer(Tool(name=flat, description=description, parameters=parameters),
                          NamedTool(name=str(inner["name"]), namespace=space, custom=True), searched)
        elif kind == TOOL_SEARCH and tool.get("execution") == "client":
            offer(Tool(name=TOOL_SEARCH, description=str(tool.get("description") or ""),
                       parameters=tool.get("parameters") or {"type": "object", "properties": {}}),
                  NamedTool(search=True), searched)
    return tools or None, searching


def _tool_choice(value: Any, tools: list[Tool] | None, named: dict[str, NamedTool]) -> tuple[Any, list[Tool] | None, bool]:
    """The tool choice, the tools it leaves offered and whether it leaves a
    web search (``allowed_tools`` keeps only those it names)."""
    if isinstance(value, str) and value in {"auto", "required", "none"}:
        return value, tools, True
    if not isinstance(value, dict):
        return None, tools, True
    if value.get("type") == "allowed_tools":
        mode = value.get("mode")
        if mode not in {"auto", "required"}:
            raise GatewayError(400, "invalid_request", f"invalid allowed_tools mode {mode!r}")
        allowed, search = set(), False
        for tool in value.get("tools") or []:
            if not isinstance(tool, dict):
                continue
            kind = str(tool.get("type") or "")
            if kind in {"function", "custom"} and tool.get("name"):
                allowed.add(flat_name(tool["namespace"], tool["name"]) if tool.get("namespace") else tool["name"])
            elif kind.startswith("web_search"):
                search = True
        for name in [n for n in named if n not in allowed]:
            del named[name]
        return mode, [t for t in tools or [] if t.name in allowed] or None, search
    if value.get("name"):
        name = flat_name(value["namespace"], value["name"]) if value.get("namespace") else value["name"]
        return {"type": "function", "name": name}, tools, True
    return None, tools, True


# Codex's side calls on its own models (magpie codex_follow.go)

#: How many conversations' models are kept (magpie ``codexLeadsCap``).
LEADS_KEPT = 512
_leads: dict[str, str] = {}
_last_lead: list[str] = []
_leads_lock = threading.Lock()


def _saw(conversation: Any, ref: str) -> None:
    """A conversation's own turn went on ``ref``."""
    with _leads_lock:
        _last_lead[:] = [ref]
        if isinstance(conversation, str) and conversation:
            _leads.pop(conversation, None)
            _leads[conversation] = ref
            while len(_leads) > LEADS_KEPT:
                _leads.pop(next(iter(_leads)))


def _config_model() -> str:
    """The model Codex's config.toml is set to, when it is one of OpenProgram's."""
    try:
        import tomllib
        from .agents.codex import config_path
        value = tomllib.loads(config_path().read_text(encoding="utf-8-sig")).get("model")
    except Exception:  # noqa: BLE001 - no config: nothing to follow
        return ""
    return value if isinstance(value, str) and "/" in value else ""


def followed(asked: Any, conversation: Any) -> str:
    """The model a call that named one of Codex's own models bare goes on:
    its conversation's, else the one Codex's last turn went on, else the
    model Codex's config names; ``""`` for none (magpie ``codexFollowTo``)."""
    if not isinstance(asked, str) or not asked.strip() or "/" in asked:
        return ""
    with _leads_lock:
        ref = (_leads.get(conversation) if isinstance(conversation, str) else None) \
            or (_last_lead[0] if _last_lead else "")
    return ref or _config_model()


def _resolve(body: dict[str, Any]) -> tuple[Model, str]:
    asked = body.get("model")
    try:
        model, level = cv.resolve_model_at(asked)
    except GatewayError as error:
        to = followed(asked, body.get("prompt_cache_key")) if error.kind == "not_found" else ""
        if not to:
            raise
        model, level = cv.resolve_model_at(to)
        return model, level or ""
    if body.get("tools") and isinstance(asked, str) and "/" in asked:
        _saw(body.get("prompt_cache_key"), cv.model_ref(model))
    return model, level


# Structured replies (magpie codex_titles.go)

def _json_schema(body: dict[str, Any]) -> dict[str, Any] | None:
    text = body.get("text") if isinstance(body.get("text"), dict) else {}
    fmt = text.get("format") if isinstance(text.get("format"), dict) else {}
    if fmt.get("type") != "json_schema" or not isinstance(fmt.get("schema"), dict):
        return None
    return fmt


def json_only(text: str) -> str:
    """A reply asked for one JSON value, cut down to it: fences, thinking
    and words around it taken off; as it came when no JSON value is in it."""
    t = text.strip()
    if "</think>" in t:
        t = t.rsplit("</think>", 1)[1].strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t[3:]
        t = t.rsplit("```", 1)[0].strip()
    for start, end in (("{", "}"), ("[", "]")):
        a, b = t.find(start), t.rfind(end)
        if a >= 0 and b > a:
            try:
                return json.dumps(json.loads(t[a:b + 1]), ensure_ascii=False)
            except ValueError:
                continue
    return text


def service_tier(value: Any) -> str | None:
    """A request's ``service_tier`` as the provider is asked it (magpie
    ``Request.Fast``/``Tier``): Codex's Fast (``priority``, and
    ``ultrafast``) as the model's fast mode, ``priority`` (OpenAI's
    priority processing; Anthropic's fast mode on a model that has one);
    ``flex`` as it is; ``auto`` and ``default`` as the provider's own."""
    if not isinstance(value, str):
        return None
    tier = value.strip().lower()
    if tier in ("priority", "ultrafast", "fast"):
        return "priority"
    return "flex" if tier == "flex" else None


def parse_request(body: Any) -> ResponsesRequest:
    if not isinstance(body, dict):
        raise GatewayError(400, "invalid_request", "the request body must be a JSON object")
    if body.get("previous_response_id"):
        # the routes give such a request its conversation (prev_response.take)
        raise GatewayError(400, "invalid_request",
                           f"Previous response with id '{body['previous_response_id']}' not found.",
                           code="previous_response_not_found", param="previous_response_id")
    model, asked = _resolve(body)
    system: list[str] = [body["instructions"]] if isinstance(body.get("instructions"), str) and body["instructions"] else []
    named: dict[str, NamedTool] = {}
    raw_input = body.get("input", [])
    found = [tool for item in raw_input if isinstance(item, dict) and item.get("type") == "tool_search_output"
             for tool in item.get("tools") or []] if isinstance(raw_input, list) else []
    tools, searching = _tools(body.get("tools"), named, found)
    choice, tools, search_allowed = _tool_choice(body.get("tool_choice"), tools, named)
    searching = searching and search_allowed
    messages = _input(model, raw_input, system, {n for n, t in named.items() if t.custom})
    reasoning = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else {}
    effort = asked or reasoning.get("effort")
    fmt = _json_schema(body)
    response_format, shape = None, False
    if fmt is not None:
        from openprogram.models.providers.structured_output import JsonSchemaOutput, build_prompt_fallback
        output = JsonSchemaOutput(schema=fmt["schema"], name=str(fmt.get("name") or "response"),
                                  strict=bool(fmt.get("strict", True)))
        if model.api == "openai-responses":
            response_format = output
        else:
            system.append(build_prompt_fallback(output))
            shape = True
    max_output = body.get("max_output_tokens")
    options = SimpleStreamOptions(
        max_tokens=max_output if isinstance(max_output, int) and not isinstance(max_output, bool) else None,
        temperature=cv.temperature(model, body.get("temperature")),
        tool_choice=choice,
        parallel_tool_calls=body.get("parallel_tool_calls") if isinstance(body.get("parallel_tool_calls"), bool) else None,
        reasoning=cv.reasoning_level(model, effort) if isinstance(effort, str) else None,
        session_id=cv.session_key(body.get("prompt_cache_key")),
        web_search=True if searching and cv.searches(model) else None,
        response_format=response_format,
        service_tier=service_tier(body.get("service_tier")),
    )
    context = Context(system_prompt="\n\n".join(system) or None, messages=messages, tools=tools)
    return ResponsesRequest(model, context, options, bool(body.get("stream")), named, searching, shape)


async def open_call(request: ResponsesRequest, open_round) -> Any:
    """The reply's call: rounds whose web searches OpenProgram's own search
    answers (``web_search.SearchCall``) when the model's provider can't
    search, else the one call ``open_round(context)`` opens."""
    if request.searched_here():
        return await web_search.SearchCall(request.model, request.context, open_round).start()
    return await open_round(request.context)


# Reply

def _usage(message: AssistantMessage | None) -> dict[str, Any]:
    counts = cv.UsageCounts.of(getattr(message, "usage", None))
    total_in = counts.input + counts.cache_read + counts.cache_write
    return {"input_tokens": total_in, "input_tokens_details": {"cached_tokens": counts.cache_read},
            "output_tokens": counts.output, "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": total_in + counts.output}


def _reasoning_item(model: Model, item_id: str, block: ThinkingContent) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "reasoning", "id": item_id,
                            "summary": [{"type": "summary_text", "text": block.thinking}]
                            if block.thinking and not block.redacted else []}
    signature = cv.client_signature(model, block.thinking_signature, native_anthropic=False)
    if signature:
        item["encrypted_content"] = signature
    return item


def _call_item(call: ToolCall, item_id: str, named: dict[str, NamedTool],
               *, model: Model | None = None) -> dict[str, Any]:
    """A call as Codex knows the tool it is to (magpie ``callTo``)."""
    _, raw_item_id = cv.split_tool_call_id(call.id)
    call_id = cv.client_tool_call_id(model, call.id, prefix="call_", max_len=64)
    expected = _item_prefix(call, named)
    if (
        raw_item_id
        and len(raw_item_id) <= 64
        and re.fullmatch(r"[a-zA-Z0-9_-]+", raw_item_id)
        and raw_item_id.startswith(expected)
    ):
        item_id = raw_item_id
    how = named.get(call.name)
    if how is not None and how.search:
        return {"type": "tool_search_call", "id": item_id, "call_id": call_id, "execution": "client",
                "arguments": call.arguments or {}, "status": "completed"}
    if how is not None and how.custom:
        value = (call.arguments or {}).get("input")
        item = {"type": "custom_tool_call", "id": item_id, "call_id": call_id, "name": how.name,
                "input": value if isinstance(value, str) else json.dumps(call.arguments or {}, ensure_ascii=False),
                "status": "completed"}
        if how.namespace:
            item["namespace"] = how.namespace
        return item
    item = {"type": "function_call", "id": item_id, "call_id": call_id, "name": call.name,
            "arguments": cv.arguments_json(call), "status": "completed"}
    if how is not None and how.namespace:
        # nothing the gateway serves seals arguments: without the empty list
        # Codex reads a namespaced call's as sealed
        item.update(name=how.name, namespace=how.namespace, encrypted_function_args=[])
    return item


def _item_prefix(call: ToolCall, named: dict[str, NamedTool]) -> str:
    how = named.get(call.name)
    if how is not None and how.search:
        return ITEM_PREFIX["tool_search_call"]
    return ITEM_PREFIX["custom_tool_call" if how is not None and how.custom else "function_call"]


def _search_item(block: ServerToolUse) -> dict[str, Any]:
    """A search that ran, as a ``web_search_call`` (magpie ``responsesSearchItem``)."""
    query = str((block.input or {}).get("query") or "") if isinstance(block.input, dict) else ""
    sources = [{"type": "url", "url": hit["url"]} for hit in block.results if isinstance(hit, dict) and hit.get("url")]
    return {"id": cv.new_id("ws_"), "type": "web_search_call",
            "status": "failed" if block.status == "failed" else "completed",
            "action": {"type": "search", "query": query, "queries": [query], "sources": sources}}


def _message_item(item_id: str, text: str) -> dict[str, Any]:
    return {"type": "message", "id": item_id, "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def _response(response_id: str, model: Model, created: int, status: str,
              output: list[dict[str, Any]], message: AssistantMessage | None = None,
              error: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"id": response_id, "object": "response", "created_at": created,
                            "status": status, "model": cv.model_ref(model), "output": output,
                            "error": error, "incomplete_details": None}
    if status == "incomplete":
        body["incomplete_details"] = {"reason": "max_output_tokens"}
    if message is not None:
        body["usage"] = _usage(message)
    return body


def response_body(request: ResponsesRequest, message: AssistantMessage) -> dict[str, Any]:
    """A whole reply as a Responses object."""
    output = []
    for block in message.content:
        if isinstance(block, TextContent) and block.text:
            output.append(_message_item(cv.new_id("msg_"), json_only(block.text) if request.shape_json else block.text))
        elif isinstance(block, ThinkingContent):
            output.append(_reasoning_item(request.model, cv.new_id("rs_"), block))
        elif isinstance(block, ToolCall):
            output.append(_call_item(block, cv.new_id(_item_prefix(block, request.named)), request.named,
                                     model=request.model))
        elif web_search.renders(block):
            output.append(_search_item(block))
    status = "incomplete" if message.stop_reason == "length" else "completed"
    return _response(cv.new_id("resp_"), request.model, int(time.time()), status, output, message)


async def stream_events(call, request: ResponsesRequest) -> AsyncIterator[bytes]:
    """The provider's events as Responses server-sent events."""
    model: Model = call.model
    response_id = cv.new_id("resp_")
    created = int(time.time())
    sequence = 0
    output: list[dict[str, Any]] = []
    open_item: dict[str, Any] | None = None  # {"kind", "at", "id", "index", "text"}

    def sse(kind: str, payload: dict[str, Any]) -> bytes:
        nonlocal sequence
        payload = {"type": kind, "sequence_number": sequence, **payload}
        sequence += 1
        return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")

    def close(block: Any = None) -> list[bytes]:
        nonlocal open_item
        if open_item is None:
            return []
        item, open_item = open_item, None
        at, item_id, text = item["index"], item["id"], item["text"]
        if item["kind"] == "text":
            out = []
            if request.shape_json:
                # held back till it is whole, then given as the one JSON value
                text = json_only(text)
                out.append(sse("response.output_text.delta", {"item_id": item_id, "output_index": at,
                                                              "content_index": 0, "delta": text}))
            done = _message_item(item_id, text)
            out += [sse("response.output_text.done", {"item_id": item_id, "output_index": at, "content_index": 0, "text": text}),
                   sse("response.content_part.done", {"item_id": item_id, "output_index": at, "content_index": 0,
                                                      "part": done["content"][0]})]
        else:
            thinking = block if isinstance(block, ThinkingContent) else ThinkingContent(thinking=text)
            done = _reasoning_item(model, item_id, thinking)
            done["summary"] = [{"type": "summary_text", "text": text}] if text else []
            out = [sse("response.reasoning_summary_text.done", {"item_id": item_id, "output_index": at, "summary_index": 0, "text": text}),
                   sse("response.reasoning_summary_part.done", {"item_id": item_id, "output_index": at, "summary_index": 0,
                                                                "part": {"type": "summary_text", "text": text}})]
        output.append(done)
        return out + [sse("response.output_item.done", {"output_index": at, "item": done})]

    def open_(kind: str, at: int) -> list[bytes]:
        nonlocal open_item
        out = close()
        item_id = cv.new_id("msg_" if kind == "text" else "rs_")
        index = len(output)
        open_item = {"kind": kind, "at": at, "id": item_id, "index": index, "text": ""}
        if kind == "text":
            added = {"type": "message", "id": item_id, "role": "assistant", "status": "in_progress", "content": []}
            return out + [sse("response.output_item.added", {"output_index": index, "item": added}),
                          sse("response.content_part.added", {"item_id": item_id, "output_index": index, "content_index": 0,
                                                              "part": {"type": "output_text", "text": "", "annotations": []}})]
        added = {"type": "reasoning", "id": item_id, "summary": []}
        return out + [sse("response.output_item.added", {"output_index": index, "item": added}),
                      sse("response.reasoning_summary_part.added", {"item_id": item_id, "output_index": index, "summary_index": 0,
                                                                    "part": {"type": "summary_text", "text": ""}})]

    yield sse("response.created", {"response": _response(response_id, model, created, "in_progress", [])})
    yield sse("response.in_progress", {"response": _response(response_id, model, created, "in_progress", [])})
    try:
        async for event in call.events():
            kind = getattr(event, "type", None)
            out: list[bytes] = []
            if kind == "text_delta" and event.delta:
                if not (open_item and open_item["kind"] == "text" and open_item["at"] == event.content_index):
                    out += open_("text", event.content_index)
                open_item["text"] += event.delta
                if not request.shape_json:
                    out.append(sse("response.output_text.delta", {"item_id": open_item["id"], "output_index": open_item["index"],
                                                                  "content_index": 0, "delta": event.delta}))
            elif kind == "text_end" and open_item and open_item["kind"] == "text" and open_item["at"] == event.content_index:
                out += close()
            elif kind == "thinking_delta" and event.delta:
                if not (open_item and open_item["kind"] == "thinking" and open_item["at"] == event.content_index):
                    out += open_("thinking", event.content_index)
                open_item["text"] += event.delta
                out.append(sse("response.reasoning_summary_text.delta", {"item_id": open_item["id"], "output_index": open_item["index"],
                                                                         "summary_index": 0, "delta": event.delta}))
            elif kind == "thinking_end":
                block = event.partial.content[event.content_index] if event.content_index < len(event.partial.content) else None
                if open_item and open_item["kind"] == "thinking" and open_item["at"] == event.content_index:
                    out += close(block)
                elif isinstance(block, ThinkingContent) and block.thinking_signature:
                    out += close()
                    item = _reasoning_item(model, cv.new_id("rs_"), block)
                    out.append(sse("response.output_item.added", {"output_index": len(output), "item": {**item, "summary": []}}))
                    out.append(sse("response.output_item.done", {"output_index": len(output), "item": item}))
                    output.append(item)
            elif kind == "toolcall_end":
                out += close()
                at = len(output)
                item = _call_item(event.tool_call, cv.new_id(_item_prefix(event.tool_call, request.named)),
                                  request.named, model=model)
                if item["type"] == "function_call":
                    out.append(sse("response.output_item.added", {"output_index": at, "item": {**item, "arguments": "", "status": "in_progress"}}))
                    out.append(sse("response.function_call_arguments.delta", {"item_id": item["id"], "output_index": at, "delta": item["arguments"]}))
                    out.append(sse("response.function_call_arguments.done", {"item_id": item["id"], "output_index": at, "arguments": item["arguments"]}))
                elif item["type"] == "custom_tool_call":
                    out.append(sse("response.output_item.added", {"output_index": at, "item": {**item, "input": "", "status": "in_progress"}}))
                else:
                    out.append(sse("response.output_item.added", {"output_index": at, "item": {**item, "status": "in_progress"}}))
                out.append(sse("response.output_item.done", {"output_index": at, "item": item}))
                output.append(item)
            elif kind == "servertool_end" and web_search.renders(event.server_tool):
                # a search arrives whole, after it ran (magpie's KSearch)
                out += close()
                at = len(output)
                item = _search_item(event.server_tool)
                out.append(sse("response.output_item.added", {"output_index": at, "item": item}))
                out.append(sse("response.web_search_call.completed", {"output_index": at, "item_id": item["id"]}))
                out.append(sse("response.output_item.done", {"output_index": at, "item": item}))
                output.append(item)
            elif kind == "done":
                out += close()
                message = event.message
                status = "incomplete" if message.stop_reason == "length" else "completed"
                out.append(sse(f"response.{status}", {"response": _response(response_id, model, created, status, output, message)}))
            for chunk in out:
                yield chunk
    except GatewayError as error:
        detail = error_body(error)["error"]
        yield sse("response.failed", {"response": _response(response_id, model, created, "failed", output,
                                                           error={"code": detail["code"], "message": detail["message"]})})
