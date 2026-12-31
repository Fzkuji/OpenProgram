"""Cross-provider tool schema & structured-output invariants across all 8 wire APIs."""

from __future__ import annotations

import copy
from types import SimpleNamespace as NS

from google.genai import types as gtypes

from openprogram.models.providers.adapters.amazon_bedrock.amazon_bedrock import (
    _convert_tool_config_bedrock,
)
from openprogram.models.providers.adapters.anthropic import anthropic as ant
from openprogram.models.providers.adapters.google.google import _build_config as build_google_config
from openprogram.models.providers.adapters.openai_completions.openai_completions import (
    _build_tools as build_openai_chat_tools,
)
from openprogram.models.providers.schema import normalize
from openprogram.models.providers.schema.strict import fixup_for_strict
from openprogram.models.providers.shared.google import convert_tools as convert_google_cli_tools
from openprogram.models.providers.shared.openai_responses import convert_responses_tools
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, Tool
from openprogram.programs import agent_tools


def _walk_schema_nodes(node, path: str = "$"):
    if isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            if key in ("properties", "patternProperties", "$defs", "definitions") and isinstance(value, dict):
                for prop_name, prop_schema in value.items():
                    yield from _walk_schema_nodes(prop_schema, f"{path}.{key}.{prop_name}")
            elif key in ("items", "additionalProperties", "not", "if", "then", "else"):
                yield from _walk_schema_nodes(value, f"{path}.{key}")
            elif key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
                for idx, branch in enumerate(value):
                    yield from _walk_schema_nodes(branch, f"{path}.{key}[{idx}]")
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            yield from _walk_schema_nodes(item, f"{path}[{idx}]")


def _check_strict_schema_invariants(name: str, schema: dict, *, is_strict: bool) -> list[tuple]:
    issues: list[tuple] = []
    for path, node in _walk_schema_nodes(schema):
        if "enum" in node and isinstance(node.get("type"), list):
            issues.append((name, path, "list-type+enum"))
        if "enum" in node and "type" not in node:
            issues.append((name, path, "untyped-enum"))
        if not is_strict:
            continue
        typ = node.get("type")
        types = typ if isinstance(typ, list) else ([typ] if isinstance(typ, str) else [])
        if "object" in types:
            if node.get("additionalProperties") is not False:
                issues.append((name, path, "strict-missing-additionalProperties-false"))
            props = node.get("properties")
            if isinstance(props, dict):
                req = set(node.get("required") or [])
                missing = sorted(set(props) - req)
                if missing:
                    issues.append((name, path, f"strict-missing-required:{missing}"))
                if isinstance(typ, list) and "null" in typ:
                    issues.append((name, path, "nullable-declared-object-not-anyOf"))
        if "array" in types and isinstance(typ, list) and "null" in typ:
            items = node.get("items")
            if isinstance(items, dict) and (items.get("type") == "object" or "properties" in items):
                issues.append((name, path, "nullable-array-of-objects-not-anyOf"))
    return issues


def test_all_91_builtin_tools_clean_across_strict_and_passthrough_providers() -> None:
    tools = agent_tools(toolset="full")
    ctx = Context(tools=tools)

    # 1. anthropic-messages (strict recent Claude)
    sonnet = Model(
        id="claude-sonnet-5-5",
        name="Claude Sonnet 5.5",
        api="anthropic-messages",
        provider="anthropic",
        base_url="https://api.anthropic.com",
    )
    ant_strict = ant._anthropic_strict_on(sonnet, is_oauth=False)
    assert ant_strict is True
    ant_built = ant._build_tools(ctx, is_oauth=False, model=sonnet, strict=ant_strict)
    assert ant_built is not None and len(ant_built) == len(tools)
    for entry in ant_built:
        assert _check_strict_schema_invariants(
            entry["name"], entry["input_schema"], is_strict=bool(entry.get("strict"))
        ) == []

    # memory_update's optional memory_changes array and its nested destination & sources must widen via anyOf, never ["object"|"array", "null"].
    mu = next(e for e in ant_built if e["name"] == "memory_update")["input_schema"]
    mc = mu["properties"]["memory_changes"]
    assert "anyOf" in mc and {"type": "null"} in mc["anyOf"]
    mc_array = next(b for b in mc["anyOf"] if b.get("type") == "array")
    item_props = mc_array["items"]["properties"]
    assert "anyOf" in item_props["destination"]
    assert {"type": "null"} in item_props["destination"]["anyOf"]
    assert "anyOf" in item_props["sources"]
    assert {"type": "null"} in item_props["sources"]["anyOf"]
    assert fixup_for_strict(mu) == mu

    # 2. anthropic-messages passthrough (third-party compat / OAuth)
    minimax = Model(
        id="MiniMax-M4",
        name="MiniMax M4",
        api="anthropic-messages",
        provider="minimax-cn",
        base_url="https://api.minimaxi.com/anthropic",
    )
    assert ant._anthropic_strict_on(minimax, is_oauth=False) is False
    mm_built = ant._build_tools(ctx, is_oauth=False, model=minimax, strict=False)
    assert mm_built is not None and len(mm_built) == len(tools)
    for entry in mm_built:
        assert "strict" not in entry
        assert _check_strict_schema_invariants(entry["name"], entry["input_schema"], is_strict=False) == []

    # 3. openai-completions (OpenAI, DeepSeek, Groq, xAI, OpenRouter, local, ...)
    for provider_id, model_id, base_url in (
        ("openai", "gpt-5.4", "https://api.openai.com/v1"),
        ("deepseek", "deepseek-chat", "https://api.deepseek.com/v1"),
    ):
        oai_model = Model(
            id=model_id,
            name=model_id,
            api="openai-completions",
            provider=provider_id,
            base_url=base_url,
        )
        oai_built = build_openai_chat_tools(ctx, oai_model)
        assert oai_built is not None and len(oai_built) == len(tools)
        for entry in oai_built:
            fn = entry["function"]
            assert _check_strict_schema_invariants(
                fn["name"], fn["parameters"], is_strict=bool(fn.get("strict"))
            ) == []

    # 4. openai-responses / azure-openai-responses / openai-codex
    for api, mid in (
        ("openai-responses", "gpt-5.4"),
        ("azure-openai-responses", "gpt-5.4"),
        ("openai-codex", "gpt-5.6-luna"),
    ):
        resp_built = convert_responses_tools(tools, api, mid)
        assert len(resp_built) == len(tools)
        for entry in resp_built:
            assert _check_strict_schema_invariants(
                entry["name"], entry["parameters"], is_strict=bool(entry.get("strict"))
            ) == []

    # 5. bedrock-converse-stream
    bed_model = Model(
        id="anthropic.claude-sonnet-4-5",
        name="Bedrock Sonnet",
        api="bedrock-converse-stream",
        provider="amazon-bedrock",
        base_url="https://bedrock-runtime.us-east-1.amazonaws.com",
    )
    bed_cfg = _convert_tool_config_bedrock(tools, "auto", bed_model)
    assert bed_cfg is not None
    bed_specs = [item["toolSpec"] for item in bed_cfg["tools"] if "toolSpec" in item]
    assert len(bed_specs) == len(tools)
    for spec in bed_specs:
        assert _check_strict_schema_invariants(
            spec["name"], spec["inputSchema"]["json"], is_strict=False
        ) == []


def test_all_91_builtin_tools_construct_real_google_and_gemini_cli_declarations() -> None:
    tools = agent_tools(toolset="full")

    # 6. google-generative-ai & google-vertex via google._build_config (OpenAPI Schema validation)
    for provider_id, base_url in (
        ("google", "https://generativelanguage.googleapis.com/v1beta"),
        ("google-vertex", "https://aiplatform.googleapis.com/v1beta1"),
    ):
        model = Model(
            id="gemini-2.5-pro",
            name="Gemini 2.5 Pro",
            api="google-generative-ai",
            provider=provider_id,
            base_url=base_url,
        )
        cfg = build_google_config(model, Context(tools=tools), SimpleStreamOptions())
        decls = cfg.tools[0].function_declarations
        assert len(decls) == len(tools)
        for decl in decls:
            for path, node in _walk_schema_nodes(decl.parameters.model_dump(exclude_none=True)):
                assert not isinstance(node.get("type"), list), (decl.name, path, node)

    # 7. gemini-subscription / google-gemini-cli (OpenAPI parameters=True & fuller parametersJsonSchema=False)
    oapi_decls = convert_google_cli_tools(tools, use_parameters=True)[0]["functionDeclarations"]
    assert len(oapi_decls) == len(tools)
    for decl in oapi_decls:
        constructed = gtypes.FunctionDeclaration(
            name=decl["name"],
            description=decl["description"],
            parameters=decl["parameters"],
        )
        assert constructed.name == decl["name"]

    fuller_decls = convert_google_cli_tools(tools, use_parameters=False)[0]["functionDeclarations"]
    assert len(fuller_decls) == len(tools)
    for decl in fuller_decls:
        constructed = gtypes.FunctionDeclaration(
            name=decl["name"],
            description=decl["description"],
            parameters_json_schema=decl["parametersJsonSchema"],
        )
        assert constructed.name == decl["name"]


def test_mcp_edge_schemas_safe_on_strict_and_gemini_openapi() -> None:
    gnarly_params = {
        "type": "object",
        "properties": {
            "nullable_array_of_objs": {
                "type": ["array", "null"],
                "description": "Nullable list of records",
                "uniqueItems": True,
                "items": {
                    "type": ["object", "null"],
                    "properties": {
                        "id": {"type": "string", "readOnly": True},
                        "count": {"type": "integer", "enum": [1, 2, None], "multipleOf": 2},
                    },
                    "required": ["id"],
                },
            },
            "tuple_items": {
                "type": "array",
                "items": [{"type": "string"}, {"type": "integer"}],
            },
            "multi_union": {
                "anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}],
            },
        },
        "required": ["nullable_array_of_objs", "tuple_items"],
    }
    original = copy.deepcopy(gnarly_params)
    tool = Tool(name="gnarly_mcp", description="Gnarly MCP tool", parameters=gnarly_params)

    # Strict normalization recursively cleans inside ["array", "null"] / ["object", "null"] and wraps in anyOf.
    strict_params = convert_responses_tools([tool], "openai-responses", "gpt-5.4")[0]["parameters"]
    assert gnarly_params == original
    assert _check_strict_schema_invariants("gnarly_mcp", strict_params, is_strict=True) == []
    arr_prop = strict_params["properties"]["nullable_array_of_objs"]
    assert "anyOf" in arr_prop and {"type": "null"} in arr_prop["anyOf"]
    item_schema = arr_prop["anyOf"][0]["items"]
    assert "anyOf" in item_schema and {"type": "null"} in item_schema["anyOf"]
    assert item_schema["anyOf"][0]["additionalProperties"] is False
    assert "anyOf" in item_schema["anyOf"][0]["properties"]["count"]

    # Gemini OpenAPI normalization produces a valid gtypes.FunctionDeclaration without losing union type info.
    gemini_params = normalize(gnarly_params, "gemini_openapi")
    assert normalize(gemini_params, "gemini_openapi") == gemini_params
    decl = gtypes.FunctionDeclaration(
        name="gnarly_mcp",
        description="Gnarly MCP tool",
        parameters=gemini_params,
    )
    assert decl.name == "gnarly_mcp"
    dumped = decl.parameters.model_dump(exclude_none=True)
    assert dumped["properties"]["multi_union"]["nullable"] is True
    assert str(dumped["properties"]["multi_union"]["type"]).endswith("STRING")


def test_anthropic_build_client_attaches_structured_output_beta_when_strict_tools_off(monkeypatch) -> None:
    captured_headers: dict[str, str] = {}

    class _FakeAnthropic:
        def __init__(self, **kwargs):
            captured_headers.update(kwargs.get("default_headers") or {})

    monkeypatch.setenv("OPENPROGRAM_STRICT_TOOLS", "0")
    monkeypatch.setattr(ant, "_sdk", lambda: NS(AsyncAnthropic=_FakeAnthropic))

    model = Model(
        id="claude-sonnet-5-5",
        name="Claude Sonnet 5.5",
        api="anthropic-messages",
        provider="anthropic",
        base_url="https://api.anthropic.com",
    )
    ant._build_client(model, "sk-ant-api-test", structured_output=True)
    beta_header = captured_headers.get("anthropic-beta", "")
    assert ant._BETA_STRUCTURED_OUTPUTS in beta_header.split(",")
